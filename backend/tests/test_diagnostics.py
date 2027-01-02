"""Comprehensive tests for coordinator quiz authoring, runner, weak topics, and tutor matching."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.db import DatabaseError
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from apps.accounts.models import AcademicProfile, AuditLog, User
from apps.catalog.models import Subject, Topic, TutorProfile, TutorSubjectOffering
from apps.diagnostics.models import (
    DiagnosticQuiz,
    QuizAnswer,
    QuizAttempt,
    QuizOption,
    QuizQuestion,
)
from apps.diagnostics.selectors import (
    WEAK_TOPIC_THRESHOLD,
    get_student_weak_topics,
    get_students_weak_topics_batch,
)
from apps.progress.models import LearningProgress, TutorEvaluation
from apps.scheduling.models import (
    DayOfWeek,
    TutorAvailability,
    TutoringRequest,
    TutoringSession,
    WeeklyClassBlock,
)

KL_TZ = ZoneInfo("Asia/Kuala_Lumpur")
TEST_PASSWORD = "UniPeerStrong123!"


def _make_user(
    email: str,
    *,
    full_name: str = "Test User",
    base_role: str = User.BaseRole.STUDENT,
    tutor_status: str = User.TutorStatus.NONE,
    is_active: bool = True,
) -> User:
    return User.objects.create_user(
        email=email,
        password=TEST_PASSWORD,
        full_name=full_name,
        base_role=base_role,
        tutor_status=tutor_status,
        is_active=is_active,
    )


def _auth_client(user: User) -> APIClient:
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _make_subject_with_topics(
    code: str,
    title: str,
    topic_names: list[str],
) -> tuple[Subject, list[Topic]]:
    subject = Subject.objects.create(
        code=code,
        title=title,
        department="Faculty of Computing and Informatics",
    )
    topics = [
        Topic.objects.create(
            subject=subject,
            name=name,
            difficulty=Topic.Difficulty.MEDIUM,
        )
        for name in topic_names
    ]
    return subject, topics


def _make_tutor(
    email: str,
    *,
    full_name: str,
    program: str | None = "B.Sc. (Hons.) Computer Science",
    student_id_no: str | None = None,
    bio: str = "Experienced peer tutor",
    max_weekly_hours: int = 10,
    tutor_status: str = User.TutorStatus.APPROVED,
    is_active: bool = True,
) -> tuple[User, TutorProfile]:
    user = _make_user(
        email,
        full_name=full_name,
        base_role=User.BaseRole.STUDENT,
        tutor_status=tutor_status,
        is_active=is_active,
    )
    if program is not None and student_id_no is not None:
        AcademicProfile.objects.create(
            user=user,
            student_id_no=student_id_no,
            program=program,
            year_of_study=3,
            cgpa=Decimal("3.80"),
        )
    profile = TutorProfile.objects.create(
        user=user,
        bio=bio,
        statement="Happy to help peers.",
        max_weekly_hours=max_weekly_hours,
    )
    return user, profile


def _make_completed_session(
    *,
    student: User,
    tutor: TutorProfile,
    subject: Subject,
    topic: Topic | None = None,
    days_ago: int = 3,
    hour: int = 14,
    start_at: datetime | None = None,
    session_status: str = TutoringSession.Status.COMPLETED,
) -> TutoringSession:
    if start_at is None:
        start_at = timezone.now().replace(minute=0, second=0, microsecond=0) - timedelta(
            days=days_ago
        )
        start_at = start_at.replace(hour=hour)
    end_at = start_at + timedelta(hours=1)
    req = TutoringRequest.objects.create(
        student=student,
        tutor=tutor,
        subject=subject,
        topic=topic,
        learning_need="Targeted topic practice.",
        requested_start_at=start_at,
        requested_end_at=end_at,
        status=TutoringRequest.Status.ACCEPTED,
    )
    return TutoringSession.objects.create(
        request=req,
        student=student,
        tutor=tutor,
        start_at=start_at,
        end_at=end_at,
        status=session_status,
    )


def _sample_questions_payload(topics: list[Topic]) -> list[dict[str, Any]]:
    return [
        {
            "topic_id": topics[0].id,
            "difficulty": "MEDIUM",
            "position": 1,
            "question_text": "Which traversal visits BST nodes in ascending order?",
            "options": [
                {"position": 1, "option_text": "Pre-order", "is_correct": False},
                {"position": 2, "option_text": "In-order", "is_correct": True},
                {"position": 3, "option_text": "Post-order", "is_correct": False},
            ],
        },
        {
            "topic_id": topics[1].id,
            "difficulty": "HARD",
            "position": 2,
            "question_text": "Which data structure powers BFS?",
            "options": [
                {"position": 1, "option_text": "Stack", "is_correct": False},
                {"position": 2, "option_text": "Queue", "is_correct": True},
            ],
        },
    ]


def _contains_key_recursively(obj: Any, target_key: str) -> bool:
    if isinstance(obj, dict):
        if target_key in obj:
            return True
        return any(_contains_key_recursively(v, target_key) for v in obj.values())
    if isinstance(obj, list):
        return any(_contains_key_recursively(item, target_key) for item in obj)
    return False


# ---------------------------------------------------------------------------
# 1. Coordinator Quiz Authoring, Immutable Revisioning & Atomic Publication
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestCoordinatorQuizAuthoringAndPublication:
    def test_draft_crud_filtering_annotations_and_topic_subject_validation(self):
        coordinator = _make_user(
            "coord@mmu.edu.my",
            full_name="Prof. Farah",
            base_role=User.BaseRole.COORDINATOR,
        )
        subj_a, topics_a = _make_subject_with_topics(
            "CSC2104",
            "Data Structures",
            ["Binary Search Trees", "Graph Traversal"],
        )
        subj_b, topics_b = _make_subject_with_topics(
            "CDS2214",
            "Database Systems",
            ["Normalization"],
        )
        client = _auth_client(coordinator)

        # Reject question topic belonging to another subject
        bad_payload = {
            "subject_id": subj_a.id,
            "title": "Mismatched Topic Quiz",
            "questions": [
                {
                    "topic_id": topics_b[0].id,
                    "difficulty": "EASY",
                    "position": 1,
                    "question_text": "Wrong subject topic?",
                    "options": [
                        {"position": 1, "option_text": "A", "is_correct": True},
                        {"position": 2, "option_text": "B", "is_correct": False},
                    ],
                }
            ],
        }
        bad_resp = client.post("/api/coordinator/quizzes/", bad_payload, format="json")
        assert bad_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert bad_resp.json()["code"] == "VALIDATION_ERROR"

        # Reject multiple correct options on draft creation (clean 400, not DB 409)
        multi_correct = {
            "subject_id": subj_a.id,
            "title": "Two Correct Options",
            "questions": [
                {
                    "topic_id": topics_a[0].id,
                    "question_text": "Two right answers?",
                    "options": [
                        {"option_text": "Yes", "is_correct": True},
                        {"option_text": "Also Yes", "is_correct": True},
                    ],
                }
            ],
        }
        mc_resp = client.post("/api/coordinator/quizzes/", multi_correct, format="json")
        assert mc_resp.status_code == status.HTTP_400_BAD_REQUEST

        # Create valid draft with nested questions & options
        create_resp = client.post(
            "/api/coordinator/quizzes/",
            {
                "subject_id": subj_a.id,
                "title": "CSC2104 Diagnostic v1",
                "questions": _sample_questions_payload(topics_a),
            },
            format="json",
        )
        assert create_resp.status_code == status.HTTP_201_CREATED
        data = create_resp.json()
        quiz_id = data["id"]
        assert data["status"] == "DRAFT"
        assert data["version"] == 1
        assert data["question_count"] == 2
        assert data["attempt_count"] == 0
        assert len(data["questions"]) == 2
        assert data["questions"][0]["options"][1]["is_correct"] is True

        # Create a second draft for subject B
        draft_b = client.post(
            "/api/coordinator/quizzes/",
            {"subject_id": subj_b.id, "title": "CDS2214 Draft"},
            format="json",
        )
        assert draft_b.status_code == status.HTTP_201_CREATED

        # List with subject_id and status filters
        list_resp = client.get(f"/api/coordinator/quizzes/?subject_id={subj_a.id}&status=DRAFT")
        assert list_resp.status_code == status.HTTP_200_OK
        results = list_resp.json()["results"]
        assert len(results) == 1
        assert results[0]["id"] == quiz_id
        assert results[0]["question_count"] == 2
        assert results[0]["attempt_count"] == 0

        # PATCH title and questions on DRAFT quiz
        patch_resp = client.patch(
            f"/api/coordinator/quizzes/{quiz_id}/",
            {"title": "CSC2104 Diagnostic Updated"},
            format="json",
        )
        assert patch_resp.status_code == status.HTTP_200_OK
        assert patch_resp.json()["title"] == "CSC2104 Diagnostic Updated"
        assert patch_resp.json()["question_count"] == 2

        # Reject PATCH changing subject_id when existing questions belong to old subject
        bad_subj_patch = client.patch(
            f"/api/coordinator/quizzes/{quiz_id}/",
            {"subject_id": subj_b.id},
            format="json",
        )
        assert bad_subj_patch.status_code == status.HTTP_400_BAD_REQUEST

        # DELETE draft succeeds with 204
        del_resp = client.delete(f"/api/coordinator/quizzes/{draft_b.json()['id']}/")
        assert del_resp.status_code == status.HTTP_204_NO_CONTENT
        assert not DiagnosticQuiz.objects.filter(pk=draft_b.json()["id"]).exists()

    def test_publish_validation_failures_and_atomic_rollback(self):
        coordinator = _make_user(
            "coord2@mmu.edu.my",
            full_name="Prof. Lim",
            base_role=User.BaseRole.COORDINATOR,
        )
        subj_a, topics_a = _make_subject_with_topics("CSC2104", "DSA", ["Trees"])
        subj_b, topics_b = _make_subject_with_topics("MAT2013", "Discrete Math", ["Logic"])
        client = _auth_client(coordinator)

        # 1. Draft with 0 questions cannot publish
        empty_draft = DiagnosticQuiz.objects.create(
            subject=subj_a,
            created_by=coordinator,
            title="No Questions Quiz",
            status=DiagnosticQuiz.Status.DRAFT,
        )
        resp = client.post(f"/api/coordinator/quizzes/{empty_draft.id}/publish/")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

        # 2. Blank title cannot publish
        blank_title = DiagnosticQuiz.objects.create(
            subject=subj_a,
            created_by=coordinator,
            title="   ",
            status=DiagnosticQuiz.Status.DRAFT,
        )
        q_bt = QuizQuestion.objects.create(
            quiz=blank_title,
            topic=topics_a[0],
            position=1,
            question_text="Valid Q",
        )
        QuizOption.objects.create(question=q_bt, position=1, option_text="A", is_correct=True)
        QuizOption.objects.create(question=q_bt, position=2, option_text="B", is_correct=False)
        resp = client.post(f"/api/coordinator/quizzes/{blank_title.id}/publish/")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

        # 3. Question with < 2 options cannot publish
        few_opts_draft = client.post(
            "/api/coordinator/quizzes/",
            {
                "subject_id": subj_a.id,
                "title": "Single Option Quiz",
                "questions": [
                    {
                        "topic_id": topics_a[0].id,
                        "question_text": "Only one option?",
                        "options": [{"option_text": "Only", "is_correct": True}],
                    }
                ],
            },
            format="json",
        ).json()
        resp = client.post(f"/api/coordinator/quizzes/{few_opts_draft['id']}/publish/")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

        # 4. Question with 0 correct options cannot publish
        no_correct_draft = client.post(
            "/api/coordinator/quizzes/",
            {
                "subject_id": subj_a.id,
                "title": "No Correct Answer Quiz",
                "questions": [
                    {
                        "topic_id": topics_a[0].id,
                        "question_text": "No right answer?",
                        "options": [
                            {"option_text": "Wrong 1", "is_correct": False},
                            {"option_text": "Wrong 2", "is_correct": False},
                        ],
                    }
                ],
            },
            format="json",
        ).json()
        resp = client.post(f"/api/coordinator/quizzes/{no_correct_draft['id']}/publish/")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

        # 5. Question with cross-subject topic in DB cannot publish
        bad_topic_quiz = DiagnosticQuiz.objects.create(
            subject=subj_a,
            created_by=coordinator,
            title="Cross Subject Topic Quiz",
            status=DiagnosticQuiz.Status.DRAFT,
        )
        q_bad = QuizQuestion.objects.create(
            quiz=bad_topic_quiz,
            topic=topics_b[0],
            position=1,
            question_text="Wrong subject",
        )
        QuizOption.objects.create(question=q_bad, position=1, option_text="A", is_correct=True)
        QuizOption.objects.create(question=q_bad, position=2, option_text="B", is_correct=False)
        resp = client.post(f"/api/coordinator/quizzes/{bad_topic_quiz.id}/publish/")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

        # 6. Atomic rollback if AuditLog write fails during publish
        valid_draft = client.post(
            "/api/coordinator/quizzes/",
            {
                "subject_id": subj_a.id,
                "title": "Atomic Publish Quiz",
                "questions": [
                    {
                        "topic_id": topics_a[0].id,
                        "question_text": "Valid question?",
                        "options": [
                            {"option_text": "Right", "is_correct": True},
                            {"option_text": "Wrong", "is_correct": False},
                        ],
                    }
                ],
            },
            format="json",
        ).json()
        with (
            patch(
                "apps.diagnostics.services.record_audit_log",
                side_effect=DatabaseError("audit log failure"),
            ),
            pytest.raises(DatabaseError),
        ):
            client.post(f"/api/coordinator/quizzes/{valid_draft['id']}/publish/")
        assert (
            DiagnosticQuiz.objects.get(pk=valid_draft["id"]).status
            == DiagnosticQuiz.Status.DRAFT
        )

    def test_immutable_published_quiz_revisioning_preserves_historical_attempts(self):
        coordinator = _make_user(
            "coord3@mmu.edu.my",
            full_name="Prof. Tan",
            base_role=User.BaseRole.COORDINATOR,
        )
        student = _make_user("stud1@mmu.edu.my", full_name="Mei Ling")
        subject, topics = _make_subject_with_topics(
            "CSC2104",
            "Data Structures",
            ["Binary Search Trees", "Graph Traversal"],
        )
        coord_client = _auth_client(coordinator)
        stud_client = _auth_client(student)

        # Create & publish v1
        v1_data = coord_client.post(
            "/api/coordinator/quizzes/",
            {
                "subject_id": subject.id,
                "title": "CSC2104 Quiz",
                "questions": _sample_questions_payload(topics),
            },
            format="json",
        ).json()
        v1_id = v1_data["id"]

        pub_v1 = coord_client.post(f"/api/coordinator/quizzes/{v1_id}/publish/")
        assert pub_v1.status_code == status.HTTP_200_OK
        assert pub_v1.json()["status"] == "PUBLISHED"
        assert pub_v1.json()["published_by_id"] == coordinator.id
        assert pub_v1.json()["published_at"] is not None

        # Verify AuditLog written on publish
        audit_v1 = AuditLog.objects.get(action="QUIZ_PUBLISHED", entity_id=str(v1_id))
        assert audit_v1.metadata == {
            "quiz_id": v1_id,
            "version": 1,
            "subject_code": "CSC2104",
            "question_count": 2,
            "supersedes_id": None,
        }

        # PATCH and DELETE on PUBLISHED quiz strictly blocked with 409 QUIZ_IMMUTABLE
        patch_pub = coord_client.patch(
            f"/api/coordinator/quizzes/{v1_id}/",
            {"title": "Illegal Edit"},
            format="json",
        )
        assert patch_pub.status_code == status.HTTP_409_CONFLICT
        assert patch_pub.json()["code"] == "QUIZ_IMMUTABLE"
        assert "create-revision" in patch_pub.json()["detail"]

        del_pub = coord_client.delete(f"/api/coordinator/quizzes/{v1_id}/")
        assert del_pub.status_code == status.HTTP_409_CONFLICT
        assert del_pub.json()["code"] == "QUIZ_IMMUTABLE"

        # Republishing already published quiz returns 409
        repub = coord_client.post(f"/api/coordinator/quizzes/{v1_id}/publish/")
        assert repub.status_code == status.HTTP_409_CONFLICT

        # Student submits an attempt against v1
        v1_questions = list(
            QuizQuestion.objects.filter(quiz_id=v1_id)
            .prefetch_related("options")
            .order_by("position")
        )
        submit_v1 = stud_client.post(
            f"/api/diagnostics/quizzes/{v1_id}/submit/",
            {
                "answers": [
                    {
                        "question_id": q.id,
                        "option_id": next(o.id for o in q.options.all() if o.is_correct),
                    }
                    for q in v1_questions
                ]
            },
            format="json",
        )
        assert submit_v1.status_code == status.HTTP_201_CREATED
        v1_attempt_id = submit_v1.json()["id"]

        # Create revision v2 (deep-clones questions & options; v1 stays PUBLISHED!)
        rev_resp = coord_client.post(f"/api/coordinator/quizzes/{v1_id}/create-revision/")
        assert rev_resp.status_code == status.HTTP_201_CREATED
        v2_data = rev_resp.json()
        v2_id = v2_data["id"]
        assert v2_data["status"] == "DRAFT"
        assert v2_data["version"] == 2
        assert v2_data["supersedes_id"] == v1_id
        assert v2_data["question_count"] == 2
        assert {q["id"] for q in v2_data["questions"]}.isdisjoint(
            {q.id for q in v1_questions}
        )
        assert DiagnosticQuiz.objects.get(pk=v1_id).status == DiagnosticQuiz.Status.PUBLISHED

        # Edit v2 draft and publish it -> v1 becomes ARCHIVED, v2 becomes PUBLISHED
        coord_client.patch(
            f"/api/coordinator/quizzes/{v2_id}/",
            {"title": "CSC2104 Quiz v2 Revised"},
            format="json",
        )
        pub_v2 = coord_client.post(f"/api/coordinator/quizzes/{v2_id}/publish/")
        assert pub_v2.status_code == status.HTTP_200_OK
        assert pub_v2.json()["status"] == "PUBLISHED"
        assert pub_v2.json()["version"] == 2
        assert DiagnosticQuiz.objects.get(pk=v1_id).status == DiagnosticQuiz.Status.ARCHIVED

        # Audit log records supersedes_id
        audit_v2 = AuditLog.objects.get(action="QUIZ_PUBLISHED", entity_id=str(v2_id))
        assert audit_v2.metadata["supersedes_id"] == v1_id
        assert audit_v2.metadata["version"] == 2

        # ARCHIVED v1 cannot be patched, deleted, or revised
        assert (
            coord_client.patch(
                f"/api/coordinator/quizzes/{v1_id}/",
                {"title": "Nope"},
                format="json",
            ).status_code
            == status.HTTP_409_CONFLICT
        )
        assert (
            coord_client.delete(f"/api/coordinator/quizzes/{v1_id}/").status_code
            == status.HTTP_409_CONFLICT
        )
        assert (
            coord_client.post(f"/api/coordinator/quizzes/{v1_id}/create-revision/").status_code
            == status.HTTP_409_CONFLICT
        )

        # Historical attempt on archived v1 remains 100% intact and readable by student
        hist_resp = stud_client.get(f"/api/diagnostics/attempts/{v1_attempt_id}/")
        assert hist_resp.status_code == status.HTTP_200_OK
        assert hist_resp.json()["quiz_id"] == v1_id
        assert hist_resp.json()["quiz_version"] == 1
        assert hist_resp.json()["score"] == "100.00"
        assert len(hist_resp.json()["answers"]) == 2


# ---------------------------------------------------------------------------
# 2. Student Quiz Runner, Non-Leaking Preview, Auto-Grading & Weak Topics
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestStudentQuizRunnerGradingAndWeakTopics:
    def test_quiz_runner_never_leaks_is_correct_and_enforces_preview_rules(self):
        coordinator = _make_user(
            "coord_prev@mmu.edu.my", base_role=User.BaseRole.COORDINATOR
        )
        admin = _make_user("admin_prev@mmu.edu.my", base_role=User.BaseRole.ADMIN)
        student = _make_user("stud_prev@mmu.edu.my")
        subject, topics = _make_subject_with_topics("CSC2104", "DSA", ["Trees", "Graphs"])

        coord_client = _auth_client(coordinator)
        admin_client = _auth_client(admin)
        stud_client = _auth_client(student)

        draft = coord_client.post(
            "/api/coordinator/quizzes/",
            {
                "subject_id": subject.id,
                "title": "Draft Secret Quiz",
                "questions": _sample_questions_payload(topics),
            },
            format="json",
        ).json()
        draft_id = draft["id"]

        pub_draft = coord_client.post(
            "/api/coordinator/quizzes/",
            {
                "subject_id": subject.id,
                "title": "Published Public Quiz",
                "questions": _sample_questions_payload(topics),
            },
            format="json",
        ).json()
        pub_id = pub_draft["id"]
        coord_client.post(f"/api/coordinator/quizzes/{pub_id}/publish/")

        # Student list sees ONLY PUBLISHED quizzes
        list_resp = stud_client.get("/api/diagnostics/quizzes/")
        assert list_resp.status_code == status.HTTP_200_OK
        items = list_resp.json()["results"]
        assert [item["id"] for item in items] == [pub_id]
        assert items[0]["latest_attempt"] is None

        # Student runner on published quiz strictly omits is_correct everywhere
        runner_resp = stud_client.get(f"/api/diagnostics/quizzes/{pub_id}/")
        assert runner_resp.status_code == status.HTTP_200_OK
        runner_json = runner_resp.json()
        assert not _contains_key_recursively(runner_json, "is_correct")
        assert [q["position"] for q in runner_json["questions"]] == [1, 2]
        assert [o["position"] for o in runner_json["questions"][0]["options"]] == [1, 2, 3]

        # Draft visibility matrix:
        # Student without preview -> 404; Student WITH preview=1 -> STILL 404!
        assert stud_client.get(f"/api/diagnostics/quizzes/{draft_id}/").status_code == 404
        assert (
            stud_client.get(f"/api/diagnostics/quizzes/{draft_id}/?preview=1").status_code == 404
        )
        # Coordinator without preview -> 404; WITH preview=1 -> 200 (and STILL no is_correct!)
        assert coord_client.get(f"/api/diagnostics/quizzes/{draft_id}/").status_code == 404
        coord_preview = coord_client.get(f"/api/diagnostics/quizzes/{draft_id}/?preview=1")
        assert coord_preview.status_code == status.HTTP_200_OK
        assert coord_preview.json()["status"] == "DRAFT"
        assert not _contains_key_recursively(coord_preview.json(), "is_correct")

        # Admin WITH preview=1 -> 200 (and no is_correct)
        admin_preview = admin_client.get(f"/api/diagnostics/quizzes/{draft_id}/?preview=1")
        assert admin_preview.status_code == status.HTTP_200_OK
        assert not _contains_key_recursively(admin_preview.json(), "is_correct")

    def test_submission_validation_autograding_attempts_isolation_and_weak_topics(self):
        coordinator = _make_user("coord_g@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        student_a = _make_user("studa@mmu.edu.my", full_name="Student A")
        student_b = _make_user("studb@mmu.edu.my", full_name="Student B")
        subj_csc, csc_topics = _make_subject_with_topics(
            "CSC2104",
            "DSA",
            ["Binary Search Trees", "Graph Traversal", "Hash Tables"],
        )
        subj_db, db_topics = _make_subject_with_topics(
            "CDS2214",
            "Databases",
            ["Normalization"],
        )

        coord_client = _auth_client(coordinator)
        client_a = _auth_client(student_a)
        client_b = _auth_client(student_b)

        # Build a 6-question quiz to test exact boundary thresholds:
        # Topic 0 (BST): 1/2 = 50.0% -> WEAK (<70%)
        # Topic 1 (Graph): 3/4 -> Wait: let's use 4 questions for Topic 1?
        # Better:
        # Topic 0 (BST): 1/2 = 50.0% -> WEAK (<70%)
        # Topic 1 (Graph): 3/4 = 75.0% -> MODERATE (70-84.9%)
        # Topic 2 (Hash): 1/1 = 100.0% -> STRONG (>=85%)
        questions_payload = [
            # Topic 0 (2 questions)
            {
                "topic_id": csc_topics[0].id,
                "position": 1,
                "question_text": "BST Q1",
                "options": [
                    {"position": 1, "option_text": "Right", "is_correct": True},
                    {"position": 2, "option_text": "Wrong", "is_correct": False},
                ],
            },
            {
                "topic_id": csc_topics[0].id,
                "position": 2,
                "question_text": "BST Q2",
                "options": [
                    {"position": 1, "option_text": "Right", "is_correct": True},
                    {"position": 2, "option_text": "Wrong", "is_correct": False},
                ],
            },
            # Topic 1 (4 questions -> 3/4 = 75.0% MODERATE)
            *[
                {
                    "topic_id": csc_topics[1].id,
                    "position": idx,
                    "question_text": f"Graph Q{idx}",
                    "options": [
                        {"position": 1, "option_text": "Right", "is_correct": True},
                        {"position": 2, "option_text": "Wrong", "is_correct": False},
                    ],
                }
                for idx in range(3, 7)
            ],
            # Topic 2 (1 question -> 1/1 = 100.0% STRONG)
            {
                "topic_id": csc_topics[2].id,
                "position": 7,
                "question_text": "Hash Q7",
                "options": [
                    {"position": 1, "option_text": "Right", "is_correct": True},
                    {"position": 2, "option_text": "Wrong", "is_correct": False},
                ],
            },
        ]
        quiz_id = coord_client.post(
            "/api/coordinator/quizzes/",
            {
                "subject_id": subj_csc.id,
                "title": "CSC2104 Full Diagnostic",
                "questions": questions_payload,
            },
            format="json",
        ).json()["id"]

        # Submitting while DRAFT -> 400 QUIZ_NOT_PUBLISHED
        draft_submit = client_a.post(
            f"/api/diagnostics/quizzes/{quiz_id}/submit/",
            {"answers": [{"question_id": 1, "option_id": 1}]},
            format="json",
        )
        assert draft_submit.status_code == status.HTTP_400_BAD_REQUEST
        assert draft_submit.json()["code"] == "QUIZ_NOT_PUBLISHED"

        coord_client.post(f"/api/coordinator/quizzes/{quiz_id}/publish/")

        # Also create & publish a DB quiz (1 question) for cross-subject filter tests
        db_quiz_id = coord_client.post(
            "/api/coordinator/quizzes/",
            {
                "subject_id": subj_db.id,
                "title": "CDS2214 Quick Check",
                "questions": [
                    {
                        "topic_id": db_topics[0].id,
                        "position": 1,
                        "question_text": "3NF question",
                        "options": [
                            {"position": 1, "option_text": "Right", "is_correct": True},
                            {"position": 2, "option_text": "Wrong", "is_correct": False},
                        ],
                    }
                ],
            },
            format="json",
        ).json()["id"]
        coord_client.post(f"/api/coordinator/quizzes/{db_quiz_id}/publish/")

        qs = list(
            QuizQuestion.objects.filter(quiz_id=quiz_id)
            .prefetch_related("options")
            .order_by("position")
        )
        db_q = QuizQuestion.objects.prefetch_related("options").get(quiz_id=db_quiz_id)

        def right_opt(q: QuizQuestion) -> int:
            return next(o.id for o in q.options.all() if o.is_correct)

        def wrong_opt(q: QuizQuestion) -> int:
            return next(o.id for o in q.options.all() if not o.is_correct)

        # Validation failures on submit:
        # 1) Missing questions
        assert (
            client_a.post(
                f"/api/diagnostics/quizzes/{quiz_id}/submit/",
                {"answers": [{"question_id": qs[0].id, "option_id": right_opt(qs[0])}]},
                format="json",
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )
        # 2) Duplicate question_id
        dup_answers = [{"question_id": q.id, "option_id": right_opt(q)} for q in qs]
        dup_answers.append({"question_id": qs[0].id, "option_id": right_opt(qs[0])})
        assert (
            client_a.post(
                f"/api/diagnostics/quizzes/{quiz_id}/submit/",
                {"answers": dup_answers},
                format="json",
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )
        # 3) Extra question from another quiz
        extra_answers = [{"question_id": q.id, "option_id": right_opt(q)} for q in qs]
        extra_answers.append({"question_id": db_q.id, "option_id": right_opt(db_q)})
        assert (
            client_a.post(
                f"/api/diagnostics/quizzes/{quiz_id}/submit/",
                {"answers": extra_answers},
                format="json",
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )
        # 4) Option from wrong question
        wrong_opt_answers = [{"question_id": q.id, "option_id": right_opt(q)} for q in qs]
        wrong_opt_answers[0] = {"question_id": qs[0].id, "option_id": right_opt(qs[1])}
        assert (
            client_a.post(
                f"/api/diagnostics/quizzes/{quiz_id}/submit/",
                {"answers": wrong_opt_answers},
                format="json",
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )

        # Valid Attempt 1: 5/7 correct = 71.43%
        # BST: 1/2 (50% WEAK), Graph: 3/4 (75% MODERATE), Hash: 1/1 (100% STRONG)
        attempt1_answers = [
            {"question_id": qs[0].id, "option_id": right_opt(qs[0])},
            {"question_id": qs[1].id, "option_id": wrong_opt(qs[1])},
            {"question_id": qs[2].id, "option_id": right_opt(qs[2])},
            {"question_id": qs[3].id, "option_id": right_opt(qs[3])},
            {"question_id": qs[4].id, "option_id": right_opt(qs[4])},
            {"question_id": qs[5].id, "option_id": wrong_opt(qs[5])},
            {"question_id": qs[6].id, "option_id": right_opt(qs[6])},
        ]
        sub1 = client_a.post(
            f"/api/diagnostics/quizzes/{quiz_id}/submit/",
            {"answers": attempt1_answers},
            format="json",
        )
        assert sub1.status_code == status.HTTP_201_CREATED
        sub1_data = sub1.json()
        attempt1_id = sub1_data["id"]
        assert sub1_data["score"] == "71.43"
        assert sub1_data["correct_count"] == 5
        assert sub1_data["total_questions"] == 7
        assert [b["status"] for b in sub1_data["topic_breakdown"]] == [
            "WEAK",
            "MODERATE",
            "STRONG",
        ]
        assert sub1_data["topic_breakdown"][0]["topic_name"] == "Binary Search Trees"
        assert sub1_data["topic_breakdown"][0]["accuracy"] == 50.0
        assert sub1_data["topic_breakdown"][1]["accuracy"] == 75.0
        assert sub1_data["topic_breakdown"][2]["accuracy"] == 100.0

        # Submit DB quiz (0/1 = 0% WEAK)
        client_a.post(
            f"/api/diagnostics/quizzes/{db_quiz_id}/submit/",
            {"answers": [{"question_id": db_q.id, "option_id": wrong_opt(db_q)}]},
            format="json",
        )

        # Student B cannot read Student A's attempt -> 404
        assert client_b.get(f"/api/diagnostics/attempts/{attempt1_id}/").status_code == 404
        assert client_b.get("/api/diagnostics/attempts/").json()["results"] == []

        # Weak topics endpoint lists WEAK first across subjects and filters by subject_id
        wt_all = client_a.get("/api/diagnostics/weak-topics/").json()
        assert [t["classification"] for t in wt_all] == ["WEAK", "WEAK", "MODERATE", "STRONG"]
        assert wt_all[0]["accuracy"] == 0.0
        assert wt_all[0]["subject_code"] == "CDS2214"
        assert wt_all[1]["accuracy"] == 50.0
        assert wt_all[1]["subject_code"] == "CSC2104"

        wt_csc = client_a.get(f"/api/diagnostics/weak-topics/?subject_id={subj_csc.id}").json()
        assert len(wt_csc) == 3
        assert all(t["subject_id"] == subj_csc.id for t in wt_csc)

        # Retake CSC quiz with 7/7 = 100% -> latest attempt replaces old weak topic!
        attempt2_answers = [{"question_id": q.id, "option_id": right_opt(q)} for q in qs]
        sub2 = client_a.post(
            f"/api/diagnostics/quizzes/{quiz_id}/submit/",
            {"answers": attempt2_answers},
            format="json",
        )
        assert sub2.status_code == status.HTTP_201_CREATED
        assert sub2.json()["score"] == "100.00"

        # Published quiz listing reflects Student A's latest attempt (100.00)
        quiz_list_a = client_a.get(f"/api/diagnostics/quizzes/?subject_id={subj_csc.id}").json()
        assert quiz_list_a["results"][0]["latest_attempt"]["attempt_id"] == sub2.json()["id"]
        assert quiz_list_a["results"][0]["latest_attempt"]["score"] == "100.00"

        # Direct selector call confirms all CSC topics are now STRONG (latest attempt used!)
        selector_csc = get_student_weak_topics(student_a.id, subject_id=subj_csc.id)
        assert WEAK_TOPIC_THRESHOLD == 70.0
        assert len(selector_csc) == 3
        assert all(item["classification"] == "STRONG" for item in selector_csc)
        assert all(item["accuracy"] == 100.0 for item in selector_csc)


# ---------------------------------------------------------------------------
# 3. 5-Factor Tutor Recommendation Engine (Direct Stubs + Monkeypatched Slots)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestTutorRecommendations:
    def test_recommendations_filtering_and_5_factor_scoring(self, monkeypatch):
        student = _make_user("learner@mmu.edu.my", full_name="Learner Student")
        other_student = _make_user("other_learner@mmu.edu.my", full_name="Peer Student")
        coordinator = _make_user("coord_r@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)

        subject, topics = _make_subject_with_topics(
            "CSC2104",
            "Data Structures",
            ["Binary Search Trees", "Graph Traversal"],
        )
        other_subject, _ = _make_subject_with_topics("CDS2214", "Databases", ["Joins"])

        # Give student a weak diagnostic topic on topics[1] ("Graph Traversal")
        quiz = DiagnosticQuiz.objects.create(
            subject=subject,
            created_by=coordinator,
            published_by=coordinator,
            title="CSC Quiz",
            status=DiagnosticQuiz.Status.PUBLISHED,
            published_at=timezone.now(),
        )
        q1 = QuizQuestion.objects.create(
            quiz=quiz,
            topic=topics[1],
            position=1,
            question_text="BFS queue?",
        )
        opt_wrong = QuizOption.objects.create(
            question=q1, position=1, option_text="Stack", is_correct=False
        )
        QuizOption.objects.create(question=q1, position=2, option_text="Queue", is_correct=True)
        att = QuizAttempt.objects.create(quiz=quiz, student=student, score=Decimal("0.00"))
        QuizAnswer.objects.create(attempt=att, question=q1, option=opt_wrong, is_correct=False)

        # Eligible Tutor 1: A+, 2 evals (5/5 and 4/4), completed progress >= 70 on weak topic
        t1_user, t1_prof = _make_tutor(
            "t1@mmu.edu.my",
            full_name="Tutor Alpha",
            student_id_no="1211100001",
            bio="Algorithm specialist",
            max_weekly_hours=10,
        )
        TutorSubjectOffering.objects.create(
            tutor=t1_prof,
            subject=subject,
            achieved_grade=TutorSubjectOffering.AchievedGrade.A_PLUS,
            approval_status=TutorSubjectOffering.ApprovalStatus.APPROVED,
        )
        # Pin sessions into the current KL ISO week so weekly booked_hours is deterministic
        # regardless of which weekday the test suite runs on.
        today_kl = timezone.localdate()
        current_week_monday = today_kl - timedelta(days=today_kl.weekday())

        s1 = _make_completed_session(
            student=other_student,
            tutor=t1_prof,
            subject=subject,
            topic=topics[1],
            start_at=datetime.combine(current_week_monday, time(10, 0), tzinfo=KL_TZ),
        )
        s2 = _make_completed_session(
            student=other_student,
            tutor=t1_prof,
            subject=subject,
            topic=topics[1],
            start_at=datetime.combine(current_week_monday, time(12, 0), tzinfo=KL_TZ),
        )
        LearningProgress.objects.create(
            session=s1,
            topic=topics[1],
            notes="Mastered BFS queue tracing",
            progress_score=85,
        )
        TutorEvaluation.objects.create(session=s1, rating=5, clarity_rating=5)
        TutorEvaluation.objects.create(session=s2, rating=4, clarity_rating=4)

        # Eligible Tutor 2: B, 0 reviews (Bayesian prior 4.2 -> 84.0), no topic mastery/profile
        t2_user, t2_prof = _make_tutor(
            "t2@mmu.edu.my",
            full_name="Tutor Beta",
            program=None,
            student_id_no=None,
            bio="Friendly tutor",
            max_weekly_hours=8,
        )
        TutorSubjectOffering.objects.create(
            tutor=t2_prof,
            subject=subject,
            achieved_grade=TutorSubjectOffering.AchievedGrade.B,
            approval_status=TutorSubjectOffering.ApprovalStatus.APPROVED,
        )
        # Session with progress_score < 70 should NOT trigger S_topic = 100
        s3 = _make_completed_session(
            student=other_student,
            tutor=t2_prof,
            subject=subject,
            topic=topics[1],
            start_at=datetime.combine(current_week_monday, time(15, 0), tzinfo=KL_TZ),
        )
        LearningProgress.objects.create(
            session=s3,
            topic=topics[1],
            notes="Still practicing",
            progress_score=65,
        )

        # Ineligible tutors (must ALL be excluded!):
        # - Inactive approved tutor
        _, t_inactive = _make_tutor(
            "tinactive@mmu.edu.my",
            full_name="Inactive Tutor",
            is_active=False,
        )
        TutorSubjectOffering.objects.create(
            tutor=t_inactive,
            subject=subject,
            achieved_grade=TutorSubjectOffering.AchievedGrade.A_PLUS,
            approval_status=TutorSubjectOffering.ApprovalStatus.APPROVED,
        )
        # - Suspended tutor
        _, t_susp = _make_tutor(
            "tsusp@mmu.edu.my",
            full_name="Suspended Tutor",
            tutor_status=User.TutorStatus.SUSPENDED,
        )
        TutorSubjectOffering.objects.create(
            tutor=t_susp,
            subject=subject,
            achieved_grade=TutorSubjectOffering.AchievedGrade.A_PLUS,
            approval_status=TutorSubjectOffering.ApprovalStatus.APPROVED,
        )
        # - Approved tutor with PENDING offering for this subject
        _, t_pend_off = _make_tutor("tpend@mmu.edu.my", full_name="Pending Offering Tutor")
        TutorSubjectOffering.objects.create(
            tutor=t_pend_off,
            subject=subject,
            achieved_grade=TutorSubjectOffering.AchievedGrade.A,
            approval_status=TutorSubjectOffering.ApprovalStatus.PENDING,
        )
        # - Approved tutor offering different subject only
        _, t_other_subj = _make_tutor("tother@mmu.edu.my", full_name="Other Subject Tutor")
        TutorSubjectOffering.objects.create(
            tutor=t_other_subj,
            subject=other_subject,
            achieved_grade=TutorSubjectOffering.AchievedGrade.A_PLUS,
            approval_status=TutorSubjectOffering.ApprovalStatus.APPROVED,
        )

        client = _auth_client(student)

        # Validation checks on query params
        assert client.get("/api/tutors/recommendations/").status_code == 400
        assert (
            client.get(
                f"/api/tutors/recommendations/?subject_id={subject.id}"
                f"&date_from=2027-02-10&date_to=2027-02-05"
            ).status_code
            == 400
        )
        assert (
            client.get(
                f"/api/tutors/recommendations/?subject_id={subject.id}"
                f"&date_from=2027-02-01&date_to=2027-02-20"
            ).status_code
            == 400
        )
        other_topic = other_subject.topics.first()
        assert (
            client.get(
                f"/api/tutors/recommendations/?subject_id={subject.id}&topic_id={other_topic.id}"
            ).status_code
            == 400
        )

        # 1) Direct call using real scheduling selectors (no availability windows yet;
        #    real weekly booked hours reflect s1+s2 = 2.0h for Tutor 1 and s3 = 1.0h for Tutor 2)
        direct_resp = client.get(f"/api/tutors/recommendations/?subject_id={subject.id}")
        assert direct_resp.status_code == status.HTTP_200_OK
        direct_items = direct_resp.json()
        assert [r["tutor_id"] for r in direct_items] == [t1_user.id, t2_user.id]
        assert direct_items[0]["available_slot_count"] == 0
        assert direct_items[0]["next_available_slot"] is None
        assert direct_items[0]["booked_hours"] == 2.0
        assert direct_items[1]["booked_hours"] == 1.0
        assert direct_items[1]["program"] == ""
        assert direct_items[1]["avg_rating"] is None
        assert direct_items[1]["avg_clarity_rating"] is None

        # Verify request.user (self) is excluded when t1_user queries recommendations
        t1_self_resp = _auth_client(t1_user).get(
            f"/api/tutors/recommendations/?subject_id={subject.id}"
        )
        assert [r["tutor_id"] for r in t1_self_resp.json()] == [t2_user.id]

        # 2) Monkeypatched batched scheduling selectors to test full 5-factor math & ranking flip!
        slot_1 = datetime(2027, 2, 2, 14, 0, tzinfo=KL_TZ)
        slot_2 = datetime(2027, 2, 3, 14, 0, tzinfo=KL_TZ)
        slot_3 = datetime(2027, 2, 4, 14, 0, tzinfo=KL_TZ)
        slot_4 = datetime(2027, 2, 5, 14, 0, tzinfo=KL_TZ)
        slot_5 = datetime(2027, 2, 6, 14, 0, tzinfo=KL_TZ)
        slot_6 = datetime(2027, 2, 7, 14, 0, tzinfo=KL_TZ)

        def fake_slots_batch(
            tutor_ids: list[int],
            student_id: int,
            date_from: date,
            date_to: date,
            duration_minutes: int = 60,
        ) -> dict[int, list[dict[str, Any]]]:
            out: dict[int, list[dict[str, Any]]] = {}
            for tid in tutor_ids:
                if tid == t1_user.id:
                    # 1 slot -> S_availability = 20
                    out[tid] = [{"start_at": slot_2, "end_at": slot_2 + timedelta(hours=1)}]
                elif tid == t2_user.id:
                    # 6 slots -> S_availability capped at 100, unsorted to test earliest selection
                    out[tid] = [
                        {"start_at": s, "end_at": s + timedelta(hours=1)}
                        for s in [slot_6, slot_2, slot_1, slot_4, slot_5, slot_3]
                    ]
                else:
                    out[tid] = []
            return out

        def fake_booked_hours_batch(
            tutor_ids: list[int],
            reference_date: date,
        ) -> dict[int, float]:
            return {
                tid: 8.0 if tid == t1_user.id else 0.0
                for tid in tutor_ids
            }

        monkeypatch.setattr(
            "apps.scheduling.selectors.compute_available_slots_batch",
            fake_slots_batch,
        )
        monkeypatch.setattr(
            "apps.scheduling.selectors.get_tutors_weekly_booked_hours_batch",
            fake_booked_hours_batch,
        )

        ranked_resp = client.get(
            f"/api/tutors/recommendations/?subject_id={subject.id}"
            f"&date_from=2027-02-01&date_to=2027-02-14"
        )
        assert ranked_resp.status_code == status.HTTP_200_OK
        ranked = ranked_resp.json()
        assert len(ranked) == 2

        # Exact expected math:
        # Tutor 1 (A+):
        #   S_grade = 100
        #   S_availability = min(100, 1*20) = 20
        #   S_rating = ((2 * 4.5 + 3 * 4.2) / 5) * 20 = ((9.0 + 12.6) / 5) * 20 = 86.4
        #   S_capacity = ((10 - 8) / 10) * 100 = 20.0
        #   S_topic = 100.0 (matched student's weak topic[1]!)
        #   match = 0.30*100 + 0.25*20 + 0.20*86.4 + 0.15*20 + 0.10*100
        #         = 30 + 5 + 17.28 + 3 + 10 = 65.28
        # Tutor 2 (B):
        #   S_grade = 70
        #   S_availability = min(100, 6*20) = 100
        #   S_rating = ((0 + 3 * 4.2) / 3) * 20 = 84.0
        #   S_capacity = ((8 - 0) / 8) * 100 = 100.0
        #   S_topic = 50.0 (progress_score=65 < 70)
        #   match = 0.30*70 + 0.25*100 + 0.20*84.0 + 0.15*100 + 0.10*50
        #         = 21 + 25 + 16.8 + 15 + 5 = 82.80
        # Tutor 2 MUST now outrank Tutor 1!
        assert [r["tutor_id"] for r in ranked] == [t2_user.id, t1_user.id]

        top = ranked[0]
        second = ranked[1]

        expected_keys = {
            "tutor_id",
            "full_name",
            "bio",
            "program",
            "achieved_grade",
            "match_score",
            "score_breakdown",
            "avg_rating",
            "avg_clarity_rating",
            "review_count",
            "booked_hours",
            "max_weekly_hours",
            "available_slot_count",
            "next_available_slot",
        }
        assert set(top.keys()) == expected_keys
        assert top["match_score"] == 82.8
        assert top["score_breakdown"] == {
            "grade": 70.0,
            "availability": 100.0,
            "rating": 84.0,
            "capacity": 100.0,
            "topic": 50.0,
        }
        assert top["available_slot_count"] == 6
        assert datetime.fromisoformat(top["next_available_slot"]["start_at"]) == slot_1

        assert second["match_score"] == 65.28
        assert second["score_breakdown"] == {
            "grade": 100.0,
            "availability": 20.0,
            "rating": 86.4,
            "capacity": 20.0,
            "topic": 100.0,
        }
        assert second["avg_rating"] == 4.5
        assert second["avg_clarity_rating"] == 4.5
        assert second["review_count"] == 2
        assert second["booked_hours"] == 8.0
        assert second["max_weekly_hours"] == 10
        assert second["program"] == "B.Sc. (Hons.) Computer Science"

        # Explicit topic_id=topics[0] (no tutor progress on topics[0]) -> S_topic = 50 for both
        explicit_topic_resp = client.get(
            f"/api/tutors/recommendations/?subject_id={subject.id}&topic_id={topics[0].id}"
        )
        by_id = {r["tutor_id"]: r for r in explicit_topic_resp.json()}
        assert by_id[t1_user.id]["score_breakdown"]["topic"] == 50.0
        assert by_id[t1_user.id]["match_score"] == 60.28


# ---------------------------------------------------------------------------
# 4. RBAC Matrix & Query Efficiency (assertNumQueries)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestRBACAndQueryEfficiency:
    def test_rbac_matrix_across_all_actors(self):
        student = _make_user("rbac_stud@mmu.edu.my")
        tutor_user, _ = _make_tutor("rbac_tutor@mmu.edu.my", full_name="RBAC Tutor")
        coordinator = _make_user("rbac_coord@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        admin = _make_user("rbac_admin@mmu.edu.my", base_role=User.BaseRole.ADMIN)
        subject, topics = _make_subject_with_topics("CSC2104", "DSA", ["Trees"])

        quiz = DiagnosticQuiz.objects.create(
            subject=subject,
            created_by=coordinator,
            published_by=coordinator,
            title="RBAC Quiz",
            status=DiagnosticQuiz.Status.PUBLISHED,
            published_at=timezone.now(),
        )
        q = QuizQuestion.objects.create(
            quiz=quiz, topic=topics[0], position=1, question_text="Q1"
        )
        opt = QuizOption.objects.create(
            question=q, position=1, option_text="A", is_correct=True
        )
        QuizOption.objects.create(question=q, position=2, option_text="B", is_correct=False)

        anon = APIClient()
        c_stud = _auth_client(student)
        c_tutor = _auth_client(tutor_user)
        c_coord = _auth_client(coordinator)
        c_admin = _auth_client(admin)

        # Coordinator-only endpoints
        for client in (anon, c_stud, c_tutor, c_admin):
            assert client.get("/api/coordinator/quizzes/").status_code == 403
            assert (
                client.post(
                    "/api/coordinator/quizzes/",
                    {"subject_id": subject.id, "title": "X"},
                    format="json",
                ).status_code
                == 403
            )
            assert client.post(f"/api/coordinator/quizzes/{quiz.id}/publish/").status_code == 403
            assert (
                client.post(f"/api/coordinator/quizzes/{quiz.id}/create-revision/").status_code
                == 403
            )
        assert c_coord.get("/api/coordinator/quizzes/").status_code == 200

        # Student-only endpoints (student & approved tutor allowed; coordinator/admin/anon blocked)
        submit_body = {"answers": [{"question_id": q.id, "option_id": opt.id}]}
        for client in (anon, c_coord, c_admin):
            assert (
                client.post(
                    f"/api/diagnostics/quizzes/{quiz.id}/submit/", submit_body, format="json"
                ).status_code
                == 403
            )
            assert client.get("/api/diagnostics/attempts/").status_code == 403
            assert client.get("/api/diagnostics/weak-topics/").status_code == 403

        for client in (c_stud, c_tutor):
            assert (
                client.post(
                    f"/api/diagnostics/quizzes/{quiz.id}/submit/", submit_body, format="json"
                ).status_code
                == 201
            )
            assert client.get("/api/diagnostics/attempts/").status_code == 200
            assert client.get("/api/diagnostics/weak-topics/").status_code == 200

        # Authenticated endpoints (quizzes list/detail + tutor recommendations)
        assert anon.get("/api/diagnostics/quizzes/").status_code == 403
        assert anon.get(f"/api/diagnostics/quizzes/{quiz.id}/").status_code == 403
        assert anon.get(f"/api/tutors/recommendations/?subject_id={subject.id}").status_code == 403

        for client in (c_stud, c_tutor, c_coord, c_admin):
            assert client.get("/api/diagnostics/quizzes/").status_code == 200
            assert client.get(f"/api/diagnostics/quizzes/{quiz.id}/").status_code == 200
            assert (
                client.get(f"/api/tutors/recommendations/?subject_id={subject.id}").status_code
                == 200
            )

    def test_constant_query_counts_no_n_plus_1(self, django_assert_num_queries):
        coordinator = _make_user("q_coord@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        student = _make_user("q_stud@mmu.edu.my")
        subject, topics = _make_subject_with_topics(
            "CSC2104",
            "DSA",
            ["Trees", "Graphs", "Hashes"],
        )

        # Seed 5 published quizzes with 3 questions x 3 options each, plus student attempts
        quizzes: list[DiagnosticQuiz] = []
        for idx in range(5):
            quiz = DiagnosticQuiz.objects.create(
                subject=subject,
                created_by=coordinator,
                published_by=coordinator,
                title=f"Perf Quiz {idx}",
                status=DiagnosticQuiz.Status.PUBLISHED,
                published_at=timezone.now(),
            )
            attempt = QuizAttempt.objects.create(
                quiz=quiz,
                student=student,
                score=Decimal("66.67"),
            )
            for pos, topic in enumerate(topics, start=1):
                q = QuizQuestion.objects.create(
                    quiz=quiz,
                    topic=topic,
                    position=pos,
                    question_text=f"Q{pos} of quiz {idx}",
                )
                o1 = QuizOption.objects.create(
                    question=q, position=1, option_text="Right", is_correct=True
                )
                QuizOption.objects.create(
                    question=q, position=2, option_text="Wrong 1", is_correct=False
                )
                QuizOption.objects.create(
                    question=q, position=3, option_text="Wrong 2", is_correct=False
                )
                QuizAnswer.objects.create(
                    attempt=attempt,
                    question=q,
                    option=o1,
                    is_correct=True,
                )
            quizzes.append(quiz)

        # Seed 5 eligible tutors with availability, class blocks, evaluations & learning progress
        other_student = _make_user("q_peer@mmu.edu.my")

        def _seed_perf_tutor(idx: int) -> None:
            t_user, t_prof = _make_tutor(
                f"q_tutor_{idx}@mmu.edu.my",
                full_name=f"Tutor {idx}",
                student_id_no=f"121190000{idx}",
            )
            TutorSubjectOffering.objects.create(
                tutor=t_prof,
                subject=subject,
                achieved_grade=TutorSubjectOffering.AchievedGrade.A,
                approval_status=TutorSubjectOffering.ApprovalStatus.APPROVED,
            )
            TutorAvailability.objects.create(
                tutor=t_prof,
                day_of_week=DayOfWeek.MONDAY,
                start_time=time(10, 0),
                end_time=time(14, 0),
                is_active=True,
            )
            WeeklyClassBlock.objects.create(
                user=t_user,
                day_of_week=DayOfWeek.MONDAY,
                start_time=time(11, 0),
                end_time=time(12, 0),
                label=f"Lecture {idx}",
            )
            sess = _make_completed_session(
                student=other_student,
                tutor=t_prof,
                subject=subject,
                topic=topics[0],
                days_ago=idx + 1,
                hour=10 + idx,
            )
            TutorEvaluation.objects.create(session=sess, rating=5, clarity_rating=4)
            LearningProgress.objects.create(
                session=sess,
                topic=topics[0],
                notes="Good progress",
                progress_score=80,
            )

        for idx in range(5):
            _seed_perf_tutor(idx)

        c_coord = _auth_client(coordinator)
        c_stud = _auth_client(student)

        # 1) Coordinator quiz list: COUNT + annotated list = 2 queries
        with django_assert_num_queries(2):
            resp = c_coord.get("/api/coordinator/quizzes/")
            assert resp.status_code == 200
            assert len(resp.json()["results"]) == 5

        # 2) Coordinator quiz detail: quiz + questions/topic prefetch + options prefetch = 3 queries
        with django_assert_num_queries(3):
            resp = c_coord.get(f"/api/coordinator/quizzes/{quizzes[0].id}/")
            assert resp.status_code == 200
            assert len(resp.json()["questions"]) == 3

        # 3) Student quiz list with latest attempt subqueries: COUNT + list = 2 queries
        with django_assert_num_queries(2):
            resp = c_stud.get("/api/diagnostics/quizzes/")
            assert resp.status_code == 200
            assert len(resp.json()["results"]) == 5

        # 4) Student quiz runner: quiz + questions/topic prefetch + options prefetch = 3 queries
        with django_assert_num_queries(3):
            resp = c_stud.get(f"/api/diagnostics/quizzes/{quizzes[0].id}/")
            assert resp.status_code == 200

        # 5) Student attempts list: COUNT + attempts + answers/question/topic/option prefetch = 3
        with django_assert_num_queries(3):
            resp = c_stud.get("/api/diagnostics/attempts/")
            assert resp.status_code == 200
            assert len(resp.json()["results"]) == 5

        # 6) Student weak topics: DISTINCT ON latest attempts + grouped answers = 2 queries
        with django_assert_num_queries(2):
            resp = c_stud.get("/api/diagnostics/weak-topics/")
            assert resp.status_code == 200
            assert len(resp.json()) == 3

        # 7) Tutor recommendations (O(1) constant 12 queries with full batched slot carving):
        #    subject check (1) + topic check (1) + offerings/tutor/user/profile (1)
        #    + eval aggregates (1) + topic match progress (1)
        #    + compute_available_slots_batch (6: profiles, booked_sec, avail, class_blocks,
        #      scheduled_sessions, pending_requests)
        #    + get_tutors_weekly_booked_hours_batch (1) = 12 constant queries for ANY tutor count!
        future_start = timezone.localdate() + timedelta(days=7)
        future_end = future_start + timedelta(days=6)
        rec_url = (
            f"/api/tutors/recommendations/?subject_id={subject.id}&topic_id={topics[0].id}"
            f"&date_from={future_start.isoformat()}&date_to={future_end.isoformat()}"
        )
        with django_assert_num_queries(12):
            resp = c_stud.get(rec_url)
            assert resp.status_code == 200
            items_5 = resp.json()
            assert len(items_5) == 5
            assert all(item["available_slot_count"] == 3 for item in items_5)

        # Adding 2 more tutors (5 -> 7) MUST keep the exact same 12 constant queries (strict O(1))!
        _seed_perf_tutor(5)
        _seed_perf_tutor(6)
        with django_assert_num_queries(12):
            resp_7 = c_stud.get(rec_url)
            assert resp_7.status_code == 200
            assert len(resp_7.json()) == 7

        # 8) Batched weak-topics selector executes constant 2 queries for multiple pairs
        with django_assert_num_queries(2):
            batch_map = get_students_weak_topics_batch(
                [(student.id, subject.id), (other_student.id, subject.id)]
            )
        assert len(batch_map[(student.id, subject.id)]) == 3
        assert batch_map[(other_student.id, subject.id)] == []
        assert batch_map[(student.id, subject.id)] == get_student_weak_topics(
            student.id, subject_id=subject.id
        )


@pytest.mark.django_db
class TestDiagnosticEdgeCases:
    def test_stale_concurrent_revision_blocked_with_409(self):
        coordinator = _make_user("coord_stale@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        subject, topics = _make_subject_with_topics("CSC2104", "DSA", ["Trees"])
        client = _auth_client(coordinator)

        v1_id = client.post(
            "/api/coordinator/quizzes/",
            {
                "subject_id": subject.id,
                "title": "Stale Base",
                "questions": [
                    {
                        "topic_id": topics[0].id,
                        "question_text": "Q1",
                        "options": [
                            {"option_text": "Yes", "is_correct": True},
                            {"option_text": "No", "is_correct": False},
                        ],
                    }
                ],
            },
            format="json",
        ).json()["id"]
        client.post(f"/api/coordinator/quizzes/{v1_id}/publish/")

        rev_a = client.post(f"/api/coordinator/quizzes/{v1_id}/create-revision/").json()["id"]
        rev_b = client.post(f"/api/coordinator/quizzes/{v1_id}/create-revision/").json()["id"]

        assert client.post(f"/api/coordinator/quizzes/{rev_a}/publish/").status_code == 200
        stale_resp = client.post(f"/api/coordinator/quizzes/{rev_b}/publish/")
        assert stale_resp.status_code == status.HTTP_409_CONFLICT
        assert stale_resp.json()["code"] == "STALE_REVISION"

    def test_threshold_boundaries_and_multi_quiz_topic_aggregation(self):
        coordinator = _make_user("coord_b@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        student = _make_user("stud_b@mmu.edu.my")
        subject, topics = _make_subject_with_topics(
            "MAT2013",
            "Discrete Math",
            ["Logic", "Induction", "Graphs"],
        )

        # Build two published quizzes that together produce exact 70.0% (7/10) and 85.0% (17/20)
        # Quiz 1: 10 questions on Logic (student gets 7/10 = 70.0% -> MODERATE)
        #         and 10 questions on Induction (student gets 8/10)
        # Quiz 2: 10 questions on Induction (student gets 9/10 -> combined 17/20 = 85.0% -> STRONG)
        #         and 10 questions on Graphs (student gets 6/10 = 60.0% -> WEAK)
        def make_pub_quiz(title: str, spec: list[tuple[Topic, int, int]]) -> None:
            quiz = DiagnosticQuiz.objects.create(
                subject=subject,
                created_by=coordinator,
                published_by=coordinator,
                title=title,
                status=DiagnosticQuiz.Status.PUBLISHED,
                published_at=timezone.now(),
            )
            pos = 1
            correct_total = 0
            q_total = 0
            attempt = QuizAttempt.objects.create(
                quiz=quiz,
                student=student,
                score=Decimal("0.00"),
            )
            for topic, count, num_correct in spec:
                for i in range(count):
                    q = QuizQuestion.objects.create(
                        quiz=quiz,
                        topic=topic,
                        position=pos,
                        question_text=f"{title} Q{pos}",
                    )
                    pos += 1
                    o_right = QuizOption.objects.create(
                        question=q, position=1, option_text="R", is_correct=True
                    )
                    o_wrong = QuizOption.objects.create(
                        question=q, position=2, option_text="W", is_correct=False
                    )
                    is_right = i < num_correct
                    QuizAnswer.objects.create(
                        attempt=attempt,
                        question=q,
                        option=o_right if is_right else o_wrong,
                        is_correct=is_right,
                    )
                    q_total += 1
                    correct_total += int(is_right)
            attempt.score = (
                Decimal(correct_total) * Decimal("100") / Decimal(q_total)
            ).quantize(Decimal("0.01"))
            attempt.save(update_fields=["score"])

        make_pub_quiz("Q1", [(topics[0], 10, 7), (topics[1], 10, 8)])
        make_pub_quiz("Q2", [(topics[1], 10, 9), (topics[2], 10, 6)])

        results = get_student_weak_topics(student.id, subject_id=subject.id)
        assert [(r["topic_name"], r["accuracy"], r["classification"]) for r in results] == [
            ("Graphs", 60.0, "WEAK"),
            ("Logic", 70.0, "MODERATE"),
            ("Induction", 85.0, "STRONG"),
        ]

    def test_recommendation_blended_clarity_rating_and_overbooked_capacity_clamp(
        self, monkeypatch
    ):
        student = _make_user("stud_blend@mmu.edu.my")
        peer = _make_user("peer_blend@mmu.edu.my")
        subject, topics = _make_subject_with_topics("CSE6214", "SE Fundamentals", ["UML"])

        t_user, t_prof = _make_tutor(
            "t_blend@mmu.edu.my",
            full_name="Blended Tutor",
            student_id_no="1211888888",
            max_weekly_hours=5,
        )
        TutorSubjectOffering.objects.create(
            tutor=t_prof,
            subject=subject,
            achieved_grade=TutorSubjectOffering.AchievedGrade.A_MINUS,
            approval_status=TutorSubjectOffering.ApprovalStatus.APPROVED,
        )
        sess = _make_completed_session(
            student=peer,
            tutor=t_prof,
            subject=subject,
            topic=topics[0],
        )
        # Distinct rating=5 and clarity_rating=3 -> avg_blended = 4.0
        TutorEvaluation.objects.create(session=sess, rating=5, clarity_rating=3)

        monkeypatch.setattr(
            "apps.scheduling.selectors.compute_available_slots_batch",
            lambda tutor_ids, **_: {tid: [] for tid in tutor_ids},
        )
        # Overbooked (7h > max 5h) -> S_capacity must clamp cleanly to 0.0
        monkeypatch.setattr(
            "apps.scheduling.selectors.get_tutors_weekly_booked_hours_batch",
            lambda tutor_ids, **_: {tid: 7.0 for tid in tutor_ids},
        )

        resp = _auth_client(student).get(f"/api/tutors/recommendations/?subject_id={subject.id}")
        assert resp.status_code == status.HTTP_200_OK
        item = resp.json()[0]
        # S_grade(A-) = 88.0
        # S_availability = 0.0
        # S_rating = ((1 * 4.0 + 3 * 4.2) / 4) * 20 = (16.6 / 4) * 20 = 83.0
        # S_capacity = 0.0
        # S_topic = 50.0
        # match = 0.30*88 + 0.25*0 + 0.20*83 + 0.15*0 + 0.10*50 = 26.4 + 16.6 + 5.0 = 48.0
        assert item["avg_rating"] == 5.0
        assert item["avg_clarity_rating"] == 3.0
        assert item["score_breakdown"] == {
            "grade": 88.0,
            "availability": 0.0,
            "rating": 83.0,
            "capacity": 0.0,
            "topic": 50.0,
        }
        assert item["match_score"] == 48.0
