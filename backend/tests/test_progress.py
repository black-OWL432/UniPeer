"""Comprehensive tests for attendance, learning progress, evaluations, analytics, and CSV export."""

from __future__ import annotations

import csv
import io
from datetime import datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
import yaml
from django.test import override_settings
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
from apps.progress.models import Attendance, LearningProgress, TutorEvaluation
from apps.scheduling.models import TutoringRequest, TutoringSession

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


def _make_tutor(
    email: str,
    *,
    full_name: str = "Peer Tutor",
    tutor_status: str = User.TutorStatus.APPROVED,
    is_active: bool = True,
    max_weekly_hours: int = 10,
) -> tuple[User, TutorProfile]:
    user = _make_user(
        email,
        full_name=full_name,
        base_role=User.BaseRole.STUDENT,
        tutor_status=tutor_status,
        is_active=is_active,
    )
    profile = TutorProfile.objects.create(
        user=user,
        bio="Experienced peer tutor",
        statement="Focused on helping students succeed",
        max_weekly_hours=max_weekly_hours,
    )
    return user, profile


def _make_subject(
    code: str = "CSC2104",
    title: str = "Data Structures and Algorithms",
    department: str = "Faculty of Computing and Informatics",
) -> Subject:
    return Subject.objects.create(code=code, title=title, department=department)


def _make_topic(
    subject: Subject,
    name: str,
    difficulty: str = Topic.Difficulty.MEDIUM,
) -> Topic:
    return Topic.objects.create(subject=subject, name=name, difficulty=difficulty)


def _make_session(
    *,
    student: User,
    tutor: TutorProfile,
    subject: Subject,
    start_at: datetime,
    end_at: datetime | None = None,
    topic: Topic | None = None,
    session_status: str = TutoringSession.Status.SCHEDULED,
) -> TutoringSession:
    end_dt = end_at or (start_at + timedelta(hours=1))
    req = TutoringRequest.objects.create(
        student=student,
        tutor=tutor,
        subject=subject,
        topic=topic,
        learning_need="Targeted concept reinforcement.",
        requested_start_at=start_at,
        requested_end_at=end_dt,
        status=TutoringRequest.Status.ACCEPTED,
    )
    return TutoringSession.objects.create(
        request=req,
        student=student,
        tutor=tutor,
        start_at=start_at,
        end_at=end_dt,
        status=session_status,
    )


def _make_quiz_attempt(
    *,
    quiz: DiagnosticQuiz,
    student: User,
    topic_results: list[tuple[Topic, bool]],
    attempted_at: datetime | None = None,
) -> QuizAttempt:
    """Create a graded QuizAttempt with QuizAnswers for the given (topic, is_correct) pairs."""
    existing_questions = list(quiz.questions.prefetch_related("options").order_by("position"))
    if not existing_questions:
        for idx, (topic, _) in enumerate(topic_results, start=1):
            question = QuizQuestion.objects.create(
                quiz=quiz,
                topic=topic,
                difficulty=QuizQuestion.Difficulty.MEDIUM,
                position=idx,
                question_text=f"SECRET_QUESTION_TEXT_{quiz.pk}_{idx}",
            )
            QuizOption.objects.create(
                question=question,
                position=1,
                option_text=f"SECRET_CORRECT_OPTION_{quiz.pk}_{idx}",
                is_correct=True,
            )
            QuizOption.objects.create(
                question=question,
                position=2,
                option_text=f"SECRET_WRONG_OPTION_{quiz.pk}_{idx}",
                is_correct=False,
            )
        existing_questions = list(quiz.questions.prefetch_related("options").order_by("position"))

    correct_count = sum(1 for _, ok in topic_results if ok)
    score = Decimal(f"{(correct_count / len(topic_results)) * 100:.2f}")
    attempt = QuizAttempt.objects.create(quiz=quiz, student=student, score=score)
    if attempted_at is not None:
        QuizAttempt.objects.filter(pk=attempt.pk).update(attempted_at=attempted_at)
        attempt.refresh_from_db()

    for question, (_, is_correct) in zip(existing_questions, topic_results, strict=True):
        opts = list(question.options.all())
        chosen = next(opt for opt in opts if opt.is_correct is is_correct)
        QuizAnswer.objects.create(
            attempt=attempt,
            question=question,
            option=chosen,
            is_correct=is_correct,
        )
    return attempt


def _client_for(user: User) -> APIClient:
    client = APIClient()
    client.force_authenticate(user=user)
    return client


# ---------------------------------------------------------------------------
# 1. Attendance & Completion (POST /api/sessions/{session_id}/attendance/)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestSessionAttendance:
    def test_present_attendance_completes_session_and_creates_inline_progress(self):
        student = _make_user("s_att@mmu.edu.my", full_name="Student One")
        tutor_user, tutor = _make_tutor("t_att@mmu.edu.my", full_name="Tutor One")
        subject = _make_subject("CSC2104", "DSA")
        topic_bst = _make_topic(subject, "Binary Search Trees")

        session = _make_session(
            student=student,
            tutor=tutor,
            subject=subject,
            start_at=timezone.now() - timedelta(hours=2),
        )

        res = _client_for(tutor_user).post(
            f"/api/sessions/{session.pk}/attendance/",
            {
                "attendance_status": "PRESENT",
                "tutor_present": True,
                "actual_duration_minutes": 65,
                "progress_entries": [
                    {
                        "topic_id": topic_bst.pk,
                        "progress_score": 82,
                        "notes": "  Mastered BST insertion and deletion invariants.  ",
                    },
                    {
                        "topic_id": None,
                        "progress_score": 75,
                        "notes": "General recursion confidence improved.",
                    },
                ],
            },
            format="json",
        )

        assert res.status_code == status.HTTP_201_CREATED
        data = res.json()
        assert data["session_id"] == session.pk
        assert data["session_status"] == TutoringSession.Status.COMPLETED
        assert data["attendance"]["attendance_status"] == "PRESENT"
        assert data["attendance"]["tutor_present"] is True
        assert data["attendance"]["actual_duration_minutes"] == 65
        assert data["attendance"]["marked_by_id"] == tutor_user.pk
        assert len(data["progress_entries"]) == 2
        assert data["progress_entries"][0]["topic_id"] == topic_bst.pk
        assert data["progress_entries"][0]["topic_name"] == "Binary Search Trees"
        assert data["progress_entries"][0]["notes"] == (
            "Mastered BST insertion and deletion invariants."
        )
        assert data["progress_entries"][1]["topic_id"] is None

        session.refresh_from_db()
        assert session.status == TutoringSession.Status.COMPLETED
        assert Attendance.objects.filter(session=session).count() == 1
        assert LearningProgress.objects.filter(session=session).count() == 2

        # Duplicate attendance returns 409 Conflict
        dup_res = _client_for(tutor_user).post(
            f"/api/sessions/{session.pk}/attendance/",
            {"attendance_status": "PRESENT", "actual_duration_minutes": 60},
            format="json",
        )
        assert dup_res.status_code == status.HTTP_409_CONFLICT
        assert dup_res.json()["code"] == "ATTENDANCE_ALREADY_RECORDED"

    def test_absent_rejects_progress_entries_and_nulls_duration(self):
        student = _make_user("s_abs@mmu.edu.my")
        tutor_user, tutor = _make_tutor("t_abs@mmu.edu.my")
        subject = _make_subject("CDS2214", "Database Systems")
        topic = _make_topic(subject, "SQL Joins")

        session = _make_session(
            student=student,
            tutor=tutor,
            subject=subject,
            start_at=timezone.now() - timedelta(hours=3),
        )

        # ABSENT + non-empty progress_entries -> 400 (UC-21/UC-22)
        bad_res = _client_for(tutor_user).post(
            f"/api/sessions/{session.pk}/attendance/",
            {
                "attendance_status": "ABSENT",
                "progress_entries": [
                    {"topic_id": topic.pk, "progress_score": 50, "notes": "Should be rejected"}
                ],
            },
            format="json",
        )
        assert bad_res.status_code == status.HTTP_400_BAD_REQUEST
        session.refresh_from_db()
        assert session.status == TutoringSession.Status.SCHEDULED
        assert not Attendance.objects.filter(session=session).exists()

        # ABSENT with no progress_entries succeeds and forces actual_duration_minutes=None
        ok_res = _client_for(tutor_user).post(
            f"/api/sessions/{session.pk}/attendance/",
            {
                "attendance_status": "ABSENT",
                "actual_duration_minutes": 45,
                "progress_entries": [],
            },
            format="json",
        )
        assert ok_res.status_code == status.HTTP_201_CREATED
        assert ok_res.json()["attendance"]["actual_duration_minutes"] is None
        assert ok_res.json()["attendance"]["tutor_present"] is True
        assert ok_res.json()["progress_entries"] == []
        session.refresh_from_db()
        assert session.status == TutoringSession.Status.COMPLETED

    def test_attendance_validation_guards_and_topic_subject_rollback(self):
        student = _make_user("s_val@mmu.edu.my")
        tutor_user, tutor = _make_tutor("t_val@mmu.edu.my")
        subj_a = _make_subject("CSC2104", "DSA")
        subj_b = _make_subject("MAT2013", "Discrete Math")
        wrong_topic = _make_topic(subj_b, "Combinatorics")

        # Future session cannot be marked
        future_session = _make_session(
            student=student,
            tutor=tutor,
            subject=subj_a,
            start_at=timezone.now() + timedelta(hours=4),
        )
        future_res = _client_for(tutor_user).post(
            f"/api/sessions/{future_session.pk}/attendance/",
            {"attendance_status": "PRESENT", "actual_duration_minutes": 60},
            format="json",
        )
        assert future_res.status_code == status.HTTP_400_BAD_REQUEST
        assert future_res.json()["code"] == "SESSION_NOT_STARTED"

        # Cancelled past session returns 409
        cancelled_session = _make_session(
            student=student,
            tutor=tutor,
            subject=subj_a,
            start_at=timezone.now() - timedelta(hours=5),
            session_status=TutoringSession.Status.CANCELLED,
        )
        cancel_res = _client_for(tutor_user).post(
            f"/api/sessions/{cancelled_session.pk}/attendance/",
            {"attendance_status": "PRESENT", "actual_duration_minutes": 60},
            format="json",
        )
        assert cancel_res.status_code == status.HTTP_409_CONFLICT
        assert cancel_res.json()["code"] == "INVALID_SESSION_STATUS"

        # Past scheduled session: missing or out-of-range duration for PRESENT/LATE -> 400
        past_session = _make_session(
            student=student,
            tutor=tutor,
            subject=subj_a,
            start_at=timezone.now() - timedelta(hours=2),
        )
        for bad_duration in (None, 0, 481):
            r = _client_for(tutor_user).post(
                f"/api/sessions/{past_session.pk}/attendance/",
                {"attendance_status": "LATE", "actual_duration_minutes": bad_duration},
                format="json",
            )
            assert r.status_code == status.HTTP_400_BAD_REQUEST

        # Topic belonging to wrong subject -> 400 + full atomic rollback
        mismatch_res = _client_for(tutor_user).post(
            f"/api/sessions/{past_session.pk}/attendance/",
            {
                "attendance_status": "PRESENT",
                "actual_duration_minutes": 60,
                "progress_entries": [
                    {"topic_id": wrong_topic.pk, "progress_score": 80, "notes": "Wrong subject"}
                ],
            },
            format="json",
        )
        assert mismatch_res.status_code == status.HTTP_400_BAD_REQUEST
        assert mismatch_res.json()["code"] == "TOPIC_SUBJECT_MISMATCH"
        past_session.refresh_from_db()
        assert past_session.status == TutoringSession.Status.SCHEDULED
        assert not Attendance.objects.filter(session=past_session).exists()

    def test_attendance_rbac_enforced(self):
        student = _make_user("s_rbac@mmu.edu.my")
        tutor_user, tutor = _make_tutor("t_rbac@mmu.edu.my")
        other_tutor_user, _ = _make_tutor("t_other@mmu.edu.my")
        suspended_tutor_user, _ = _make_tutor(
            "t_susp@mmu.edu.my", tutor_status=User.TutorStatus.SUSPENDED
        )
        coordinator = _make_user("c_rbac@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        admin = _make_user("a_rbac@mmu.edu.my", base_role=User.BaseRole.ADMIN)
        subject = _make_subject("CSE6214", "SE Fundamentals")

        session = _make_session(
            student=student,
            tutor=tutor,
            subject=subject,
            start_at=timezone.now() - timedelta(hours=2),
        )
        payload = {"attendance_status": "PRESENT", "actual_duration_minutes": 60}

        # Unauthenticated
        assert APIClient().post(
            f"/api/sessions/{session.pk}/attendance/", payload, format="json"
        ).status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN)

        for forbidden_user in (
            student,
            other_tutor_user,
            suspended_tutor_user,
            coordinator,
            admin,
        ):
            r = _client_for(forbidden_user).post(
                f"/api/sessions/{session.pk}/attendance/", payload, format="json"
            )
            assert r.status_code == status.HTTP_403_FORBIDDEN

        # Nonexistent session -> 404
        assert (
            _client_for(tutor_user)
            .post("/api/sessions/999999/attendance/", payload, format="json")
            .status_code
            == status.HTTP_404_NOT_FOUND
        )


# ---------------------------------------------------------------------------
# 2. Additional Learning Progress (POST /api/sessions/{session_id}/progress/)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestSessionProgress:
    def test_add_progress_requires_present_or_late_attendance(self):
        student = _make_user("s_prog@mmu.edu.my")
        tutor_user, tutor = _make_tutor("t_prog@mmu.edu.my")
        subj = _make_subject("CSC2104", "DSA")
        other_subj = _make_subject("CDS2214", "DB")
        topic_ok = _make_topic(subj, "Hash Tables")
        topic_other = _make_topic(other_subj, "Normalization")

        # Session without attendance -> 409
        unmarked = _make_session(
            student=student,
            tutor=tutor,
            subject=subj,
            start_at=timezone.now() - timedelta(hours=6),
        )
        r_missing = _client_for(tutor_user).post(
            f"/api/sessions/{unmarked.pk}/progress/",
            {"topic_id": topic_ok.pk, "progress_score": 70, "notes": "Cannot add yet"},
            format="json",
        )
        assert r_missing.status_code == status.HTTP_409_CONFLICT
        assert r_missing.json()["code"] == "ATTENDANCE_REQUIRED"

        # Session with ABSENT attendance -> 409 (UC-22)
        absent_session = _make_session(
            student=student,
            tutor=tutor,
            subject=subj,
            start_at=timezone.now() - timedelta(hours=4),
            session_status=TutoringSession.Status.COMPLETED,
        )
        Attendance.objects.create(
            session=absent_session,
            attendance_status=Attendance.AttendanceStatus.ABSENT,
            actual_duration_minutes=None,
            marked_by=tutor_user,
        )
        r_absent = _client_for(tutor_user).post(
            f"/api/sessions/{absent_session.pk}/progress/",
            {"topic_id": topic_ok.pk, "progress_score": 70, "notes": "Student was absent"},
            format="json",
        )
        assert r_absent.status_code == status.HTTP_409_CONFLICT
        assert r_absent.json()["code"] == "STUDENT_ABSENT"

        # Session with LATE attendance -> 201
        late_session = _make_session(
            student=student,
            tutor=tutor,
            subject=subj,
            start_at=timezone.now() - timedelta(hours=2),
            session_status=TutoringSession.Status.COMPLETED,
        )
        Attendance.objects.create(
            session=late_session,
            attendance_status=Attendance.AttendanceStatus.LATE,
            actual_duration_minutes=45,
            marked_by=tutor_user,
        )
        r_ok = _client_for(tutor_user).post(
            f"/api/sessions/{late_session.pk}/progress/",
            {"topic_id": topic_ok.pk, "progress_score": 88, "notes": "Strong collision handling"},
            format="json",
        )
        assert r_ok.status_code == status.HTTP_201_CREATED
        assert r_ok.json()["progress_score"] == 88
        assert r_ok.json()["topic_name"] == "Hash Tables"

        # Blank notes -> 400
        r_blank = _client_for(tutor_user).post(
            f"/api/sessions/{late_session.pk}/progress/",
            {"topic_id": topic_ok.pk, "progress_score": 80, "notes": "    "},
            format="json",
        )
        assert r_blank.status_code == status.HTTP_400_BAD_REQUEST

        # Wrong-subject topic -> 400
        r_wrong = _client_for(tutor_user).post(
            f"/api/sessions/{late_session.pk}/progress/",
            {"topic_id": topic_other.pk, "progress_score": 80, "notes": "Wrong subject"},
            format="json",
        )
        assert r_wrong.status_code == status.HTTP_400_BAD_REQUEST
        assert r_wrong.json()["code"] == "TOPIC_SUBJECT_MISMATCH"

        # Different tutor -> 403
        other_tutor_user, _ = _make_tutor("t_prog_other@mmu.edu.my")
        r_other = _client_for(other_tutor_user).post(
            f"/api/sessions/{late_session.pk}/progress/",
            {"topic_id": topic_ok.pk, "progress_score": 80, "notes": "Not my session"},
            format="json",
        )
        assert r_other.status_code == status.HTTP_403_FORBIDDEN


# ---------------------------------------------------------------------------
# 3. Student Progress Summary & Dynamic Mastery Deltas (GET /api/progress/summary/)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestProgressSummaryAndDeltas:
    def test_empty_summary_returns_null_attendance_rate_and_zero_hours(self):
        student = _make_user("s_empty@mmu.edu.my")
        _, tutor = _make_tutor("t_empty@mmu.edu.my")
        subj = _make_subject("CSC2104", "DSA")

        # Future SCHEDULED and past CANCELLED sessions must not count as past sessions
        _make_session(
            student=student,
            tutor=tutor,
            subject=subj,
            start_at=timezone.now() + timedelta(days=2),
            session_status=TutoringSession.Status.SCHEDULED,
        )
        _make_session(
            student=student,
            tutor=tutor,
            subject=subj,
            start_at=timezone.now() - timedelta(days=2),
            session_status=TutoringSession.Status.CANCELLED,
        )

        res = _client_for(student).get("/api/progress/summary/")
        assert res.status_code == status.HTTP_200_OK
        assert res.json() == {
            "student_id": student.pk,
            "total_sessions": 0,
            "attended_sessions": 0,
            "attendance_rate": None,
            "total_tutoring_hours": 0.0,
            "avg_progress_score": None,
            "subject_trends": [],
            "timeline": [],
        }

    def test_mastery_deltas_from_quiz_baseline_and_prior_progress_plus_filters_and_rbac(
        self, django_assert_num_queries
    ):
        student = _make_user("s_delta@mmu.edu.my")
        other_student = _make_user("s_delta_other@mmu.edu.my")
        tutor_user, tutor = _make_tutor("t_delta@mmu.edu.my")
        coordinator = _make_user("c_delta@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        admin = _make_user("a_delta@mmu.edu.my", base_role=User.BaseRole.ADMIN)

        subj_csc = _make_subject("CSC2104", "DSA")
        subj_db = _make_subject("CDS2214", "Database Systems")
        topic_graph = _make_topic(subj_csc, "Graph Traversal")
        topic_sql = _make_topic(subj_db, "SQL Joins")

        # Diagnostic quiz taken at T-15d: 1/2 correct on Graph Traversal -> 50.0% baseline
        quiz = DiagnosticQuiz.objects.create(
            subject=subj_csc,
            created_by=coordinator,
            title="CSC Quiz",
            status=DiagnosticQuiz.Status.PUBLISHED,
        )
        now = timezone.now()
        _make_quiz_attempt(
            quiz=quiz,
            student=student,
            topic_results=[(topic_graph, True), (topic_graph, False)],
            attempted_at=now - timedelta(days=15),
        )

        # Session 1 at T-10d (PRESENT, 60m): Graph Traversal score=70 (+20 vs 50% quiz) & SQL=60
        s1_start = now - timedelta(days=10)
        s1 = _make_session(
            student=student,
            tutor=tutor,
            subject=subj_csc,
            start_at=s1_start,
            session_status=TutoringSession.Status.COMPLETED,
        )
        Attendance.objects.create(
            session=s1,
            attendance_status=Attendance.AttendanceStatus.PRESENT,
            actual_duration_minutes=60,
            marked_by=tutor_user,
        )
        lp1 = LearningProgress.objects.create(
            session=s1,
            topic=topic_graph,
            progress_score=70,
            notes="Initial BFS mastery",
        )
        LearningProgress.objects.filter(pk=lp1.pk).update(created_at=s1_start + timedelta(hours=1))

        # Session 2 at T-7d (LATE, 45m): DB subject, SQL Joins (no prior quiz -> delta=None)
        s2_start = now - timedelta(days=7)
        s2 = _make_session(
            student=student,
            tutor=tutor,
            subject=subj_db,
            start_at=s2_start,
            session_status=TutoringSession.Status.COMPLETED,
        )
        Attendance.objects.create(
            session=s2,
            attendance_status=Attendance.AttendanceStatus.LATE,
            actual_duration_minutes=45,
            marked_by=tutor_user,
        )
        lp2 = LearningProgress.objects.create(
            session=s2,
            topic=topic_sql,
            progress_score=60,
            notes="Reviewed inner vs outer joins",
        )
        LearningProgress.objects.filter(pk=lp2.pk).update(created_at=s2_start + timedelta(hours=1))

        # Session 3 at T-3d (PRESENT, 75m): Graph Traversal score=85 (+15 vs prior LP 70)
        s3_start = now - timedelta(days=3)
        s3 = _make_session(
            student=student,
            tutor=tutor,
            subject=subj_csc,
            start_at=s3_start,
            session_status=TutoringSession.Status.COMPLETED,
        )
        Attendance.objects.create(
            session=s3,
            attendance_status=Attendance.AttendanceStatus.PRESENT,
            actual_duration_minutes=75,
            marked_by=tutor_user,
        )
        lp3 = LearningProgress.objects.create(
            session=s3,
            topic=topic_graph,
            progress_score=85,
            notes="Clean DFS recursion trace",
        )
        LearningProgress.objects.filter(pk=lp3.pk).update(created_at=s3_start + timedelta(hours=1))

        # A quiz taken AFTER lp1/lp3 (at T-1d) must NOT retroactively affect lp1's baseline
        _make_quiz_attempt(
            quiz=quiz,
            student=student,
            topic_results=[(topic_graph, True), (topic_graph, True)],
            attempted_at=now - timedelta(days=1),
        )

        # Session 4 at T-2d (ABSENT): counts in total_sessions but not attended_sessions
        s4 = _make_session(
            student=student,
            tutor=tutor,
            subject=subj_csc,
            start_at=now - timedelta(days=2),
            session_status=TutoringSession.Status.COMPLETED,
        )
        Attendance.objects.create(
            session=s4,
            attendance_status=Attendance.AttendanceStatus.ABSENT,
            actual_duration_minutes=None,
            marked_by=tutor_user,
        )

        # Verify bounded query count (no N+1s: 1 session agg + 1 LP fetch + 1 quiz baseline agg)
        student_client = _client_for(student)
        with django_assert_num_queries(3):
            res = student_client.get("/api/progress/summary/")
        assert res.status_code == status.HTTP_200_OK
        body = res.json()

        assert body["student_id"] == student.pk
        assert body["total_sessions"] == 4
        assert body["attended_sessions"] == 3
        assert body["attendance_rate"] == 75.0
        assert body["total_tutoring_hours"] == 3.0  # (60 + 45 + 75) / 60
        assert body["avg_progress_score"] == 71.67  # (70 + 60 + 85) / 3

        assert len(body["timeline"]) == 3
        assert [t["id"] for t in body["timeline"]] == [lp1.pk, lp2.pk, lp3.pk]
        assert body["timeline"][0]["progress_delta"] == 20.0  # 70 - 50 (quiz baseline)
        assert body["timeline"][1]["progress_delta"] is None  # no baseline
        assert body["timeline"][2]["progress_delta"] == 15.0  # 85 - 70 (prior LP)

        assert len(body["subject_trends"]) == 2
        trends_by_code = {t["subject_code"]: t for t in body["subject_trends"]}
        assert trends_by_code["CSC2104"]["avg_progress_score"] == 77.5
        assert trends_by_code["CSC2104"]["latest_progress_score"] == 85
        assert trends_by_code["CSC2104"]["avg_progress_delta"] == 17.5
        assert trends_by_code["CDS2214"]["avg_progress_delta"] is None

        # Filtering by date_from starting at T-5d still preserves lp3's +15.0 delta from lp1!
        date_from = timezone.localdate(now - timedelta(days=5)).isoformat()
        filtered = student_client.get(
            f"/api/progress/summary/?subject_id={subj_csc.pk}&date_from={date_from}"
        )
        assert filtered.status_code == status.HTTP_200_OK
        f_body = filtered.json()
        assert f_body["total_sessions"] == 2  # s3 + s4
        assert f_body["attended_sessions"] == 1
        assert len(f_body["timeline"]) == 1
        assert f_body["timeline"][0]["id"] == lp3.pk
        assert f_body["timeline"][0]["progress_delta"] == 15.0

        # Invalid date window rejected with 400
        bad_dates = student_client.get(
            "/api/progress/summary/?date_from=2027-02-10&date_to=2027-02-01"
        )
        assert bad_dates.status_code == status.HTTP_400_BAD_REQUEST

        # RBAC: other student cannot inspect student's summary
        assert (
            _client_for(other_student)
            .get(f"/api/progress/summary/?student_id={student.pk}")
            .status_code
            == status.HTTP_403_FORBIDDEN
        )

        # Coordinator and Admin can pass ?student_id=
        for privileged in (coordinator, admin):
            r_priv = _client_for(privileged).get(f"/api/progress/summary/?student_id={student.pk}")
            assert r_priv.status_code == status.HTTP_200_OK
            assert r_priv.json()["student_id"] == student.pk
            assert r_priv.json()["total_sessions"] == 4

        assert (
            _client_for(coordinator)
            .get("/api/progress/summary/?student_id=999999")
            .status_code
            == status.HTTP_404_NOT_FOUND
        )


# ---------------------------------------------------------------------------
# 4. Dual-Score Tutor Evaluations (POST /api/sessions/{session_id}/evaluate/)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestSessionEvaluation:
    def test_submit_evaluation_aggregates_and_blocks_duplicate_or_incomplete(self):
        s1_user = _make_user("s_eval1@mmu.edu.my")
        s2_user = _make_user("s_eval2@mmu.edu.my")
        tutor_user, tutor = _make_tutor("t_eval@mmu.edu.my")
        coordinator = _make_user("c_eval@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        subj = _make_subject("CSC2104", "DSA")

        now = timezone.now()
        completed_1 = _make_session(
            student=s1_user,
            tutor=tutor,
            subject=subj,
            start_at=now - timedelta(days=2),
            session_status=TutoringSession.Status.COMPLETED,
        )
        completed_2 = _make_session(
            student=s2_user,
            tutor=tutor,
            subject=subj,
            start_at=now - timedelta(days=1),
            session_status=TutoringSession.Status.COMPLETED,
        )
        scheduled = _make_session(
            student=s1_user,
            tutor=tutor,
            subject=subj,
            start_at=now + timedelta(days=1),
            session_status=TutoringSession.Status.SCHEDULED,
        )

        # First student submits evaluation -> 201
        r1 = _client_for(s1_user).post(
            f"/api/sessions/{completed_1.pk}/evaluate/",
            {"rating": 5, "clarity_rating": 4, "feedback": "  Clear step-by-step explanation.  "},
            format="json",
        )
        assert r1.status_code == status.HTTP_201_CREATED
        d1 = r1.json()
        assert d1["evaluation"]["rating"] == 5
        assert d1["evaluation"]["clarity_rating"] == 4
        assert d1["evaluation"]["feedback"] == "Clear step-by-step explanation."
        assert d1["tutor_summary"] == {
            "tutor_id": tutor.user_id,
            "avg_rating": 5.0,
            "avg_clarity_rating": 4.0,
            "review_count": 1,
        }

        # Duplicate evaluation -> 409
        r_dup = _client_for(s1_user).post(
            f"/api/sessions/{completed_1.pk}/evaluate/",
            {"rating": 3, "clarity_rating": 3},
            format="json",
        )
        assert r_dup.status_code == status.HTTP_409_CONFLICT
        assert r_dup.json()["code"] == "EVALUATION_ALREADY_EXISTS"

        # Second student evaluates -> aggregated tutor averages update cleanly
        r2 = _client_for(s2_user).post(
            f"/api/sessions/{completed_2.pk}/evaluate/",
            {"rating": 4, "clarity_rating": 5},
            format="json",
        )
        assert r2.status_code == status.HTTP_201_CREATED
        assert r2.json()["tutor_summary"] == {
            "tutor_id": tutor.user_id,
            "avg_rating": 4.5,
            "avg_clarity_rating": 4.5,
            "review_count": 2,
        }

        # SCHEDULED (not completed) session -> 409
        r_sched = _client_for(s1_user).post(
            f"/api/sessions/{scheduled.pk}/evaluate/",
            {"rating": 5, "clarity_rating": 5},
            format="json",
        )
        assert r_sched.status_code == status.HTTP_409_CONFLICT
        assert r_sched.json()["code"] == "SESSION_NOT_COMPLETED"

        # Out-of-range rating -> 400
        assert (
            _client_for(s1_user)
            .post(
                f"/api/sessions/{completed_1.pk}/evaluate/",
                {"rating": 6, "clarity_rating": 4},
                format="json",
            )
            .status_code
            == status.HTTP_400_BAD_REQUEST
        )

        # RBAC: non-owning student, tutor, and coordinator get 403
        for forbidden in (s2_user, tutor_user, coordinator):
            assert (
                _client_for(forbidden)
                .post(
                    f"/api/sessions/{completed_1.pk}/evaluate/",
                    {"rating": 5, "clarity_rating": 5},
                    format="json",
                )
                .status_code
                == status.HTTP_403_FORBIDDEN
            )


# ---------------------------------------------------------------------------
# 5. Coordinator Analytics Overview & De-Identified CSV Export
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestCoordinatorAnalyticsAndCsvExport:
    def test_empty_analytics_overview_and_csv_400_no_audit(self):
        coordinator = _make_user("c_empty@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        client = _client_for(coordinator)

        res = client.get("/api/analytics/overview/")
        assert res.status_code == status.HTTP_200_OK
        assert res.json() == {
            "kpis": {
                "total_sessions": 0,
                "completed_sessions": 0,
                "attendance_rate": None,
                "attendance_sample_size": 0,
                "avg_rating": None,
                "avg_clarity_rating": None,
                "rating_sample_size": 0,
                "avg_mastery_score": None,
                "avg_mastery_delta": None,
            },
            "weekly_series": [],
            "top_weak_topics": [],
            "tutor_leaderboard": [],
        }

        # Empty CSV export returns 400 NO_DATA_TO_EXPORT and writes ZERO audit logs
        audit_before = AuditLog.objects.count()
        csv_res = client.get("/api/analytics/export.csv")
        assert csv_res.status_code == status.HTTP_400_BAD_REQUEST
        assert csv_res.json()["code"] == "NO_DATA_TO_EXPORT"
        assert AuditLog.objects.count() == audit_before

        # Invalid date window -> 400
        assert (
            client.get(
                "/api/analytics/overview/?date_from=2027-03-10&date_to=2027-03-01"
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )
        assert (
            client.get(
                "/api/analytics/export.csv?date_from=2027-03-10&date_to=2027-03-01"
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )

    def test_analytics_overview_kpis_weak_topics_leaderboard_filters_and_csv_deidentification(self):
        coordinator = _make_user("c_ana@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        admin = _make_user("a_ana@mmu.edu.my", base_role=User.BaseRole.ADMIN)

        # Students with distinct PII that MUST NEVER appear in CSV
        student_1 = _make_user("secret.student.one@mmu.edu.my", full_name="Confidential Alice Tan")
        AcademicProfile.objects.create(
            user=student_1,
            student_id_no="1229998881",
            program="CS",
            year_of_study=2,
            cgpa=Decimal("3.40"),
        )
        student_2 = _make_user("secret.student.two@mmu.edu.my", full_name="Confidential Bob Lim")

        # Approved tutor 1, approved tutor 2, and suspended tutor (excluded from leaderboard)
        tutor_1_user, tutor_1 = _make_tutor(
            "tutor1.private@mmu.edu.my", full_name="Aiman Hakim", max_weekly_hours=12
        )
        tutor_2_user, tutor_2 = _make_tutor(
            "tutor2.private@mmu.edu.my", full_name="Nurul Huda", max_weekly_hours=8
        )
        _make_tutor(
            "suspended.tutor@mmu.edu.my",
            full_name="Suspended Tutor",
            tutor_status=User.TutorStatus.SUSPENDED,
        )

        subj_fci = _make_subject(
            "CSC2104", "Data Structures", department="Faculty of Computing and Informatics"
        )
        subj_fob = _make_subject(
            "BUS1010", "Business Statistics", department="Faculty of Management"
        )
        topic_weak = _make_topic(subj_fci, "Graph Traversal")
        topic_strong = _make_topic(subj_fci, "Binary Search Trees")
        topic_bus = _make_topic(subj_fob, "Hypothesis Testing")

        TutorSubjectOffering.objects.create(
            tutor=tutor_1,
            subject=subj_fci,
            achieved_grade=TutorSubjectOffering.AchievedGrade.A_PLUS,
            approval_status=TutorSubjectOffering.ApprovalStatus.APPROVED,
        )
        # PENDING offering must NOT appear in approved_subjects
        TutorSubjectOffering.objects.create(
            tutor=tutor_1,
            subject=subj_fob,
            achieved_grade=TutorSubjectOffering.AchievedGrade.A,
            approval_status=TutorSubjectOffering.ApprovalStatus.PENDING,
        )
        TutorSubjectOffering.objects.create(
            tutor=tutor_2,
            subject=subj_fob,
            achieved_grade=TutorSubjectOffering.AchievedGrade.A,
            approval_status=TutorSubjectOffering.ApprovalStatus.APPROVED,
        )

        now = timezone.now()
        today_local = timezone.localdate(now)
        current_monday = today_local - timedelta(days=today_local.weekday())
        prev_monday = current_monday - timedelta(days=7)

        # Diagnostic quiz attempts:
        # student_1: Graph Traversal 0% (weak), BST 100% (strong)
        # student_2: attempt 1 -> Graph Traversal 0%, BST 0%; attempt 2 -> Graph 0%, BST 100%
        # Result: Graph Traversal = 2/2 weak (100%), BST = 0/2 weak (not in top_weak_topics!)
        quiz = DiagnosticQuiz.objects.create(
            subject=subj_fci,
            created_by=coordinator,
            title="CSC Diagnostic",
            status=DiagnosticQuiz.Status.PUBLISHED,
        )
        quiz_time_1 = datetime.combine(prev_monday - timedelta(days=2), time(9, 0), tzinfo=KL_TZ)
        _make_quiz_attempt(
            quiz=quiz,
            student=student_1,
            topic_results=[(topic_weak, False), (topic_strong, True)],
            attempted_at=quiz_time_1,
        )
        _make_quiz_attempt(
            quiz=quiz,
            student=student_2,
            topic_results=[(topic_weak, False), (topic_strong, False)],
            attempted_at=quiz_time_1,
        )
        _make_quiz_attempt(
            quiz=quiz,
            student=student_2,
            topic_results=[(topic_weak, False), (topic_strong, True)],
            attempted_at=quiz_time_1 + timedelta(hours=2),
        )

        # Previous week FCI sessions for tutor_1:
        # Session 1: COMPLETED, PRESENT + tutor_present=True (counts attended)
        s1_start = datetime.combine(prev_monday + timedelta(days=1), time(14, 0), tzinfo=KL_TZ)
        s1 = _make_session(
            student=student_1,
            tutor=tutor_1,
            subject=subj_fci,
            start_at=s1_start,
            session_status=TutoringSession.Status.COMPLETED,
        )
        Attendance.objects.create(
            session=s1,
            attendance_status=Attendance.AttendanceStatus.PRESENT,
            tutor_present=True,
            actual_duration_minutes=60,
            marked_by=tutor_1_user,
        )
        lp1 = LearningProgress.objects.create(
            session=s1,
            topic=topic_weak,
            progress_score=60,
            notes="PRIVATE_SESSION_NOTE_ALPHA_DO_NOT_EXPORT",
        )
        LearningProgress.objects.filter(pk=lp1.pk).update(created_at=s1_start + timedelta(hours=1))
        TutorEvaluation.objects.create(
            session=s1,
            rating=5,
            clarity_rating=4,
            feedback="PRIVATE_FEEDBACK_TEXT_DO_NOT_EXPORT",
        )

        # Session 2: COMPLETED, PRESENT + tutor_present=False (must NOT count as attended in UC-17!)
        s2_start = datetime.combine(prev_monday + timedelta(days=2), time(14, 0), tzinfo=KL_TZ)
        s2 = _make_session(
            student=student_2,
            tutor=tutor_1,
            subject=subj_fci,
            start_at=s2_start,
            session_status=TutoringSession.Status.COMPLETED,
        )
        Attendance.objects.create(
            session=s2,
            attendance_status=Attendance.AttendanceStatus.PRESENT,
            tutor_present=False,
            actual_duration_minutes=60,
            marked_by=tutor_1_user,
        )

        # Session 3: COMPLETED (this week, started in past), LATE + tutor_present=True (attended)
        # Ensure s3_start is guaranteed inside current ISO week and <= now
        this_week_past = min(
            now - timedelta(hours=2),
            datetime.combine(current_monday, time(10, 0), tzinfo=KL_TZ),
        )
        # If now is Monday before 10:00 KL, use current_monday 00:05
        week_start_kl = datetime.combine(current_monday, time(0, 0), tzinfo=KL_TZ)
        if this_week_past < week_start_kl:
            this_week_past = week_start_kl + timedelta(minutes=1)
        s3 = _make_session(
            student=student_1,
            tutor=tutor_1,
            subject=subj_fci,
            start_at=this_week_past,
            end_at=this_week_past + timedelta(minutes=90),
            session_status=TutoringSession.Status.COMPLETED,
        )
        Attendance.objects.create(
            session=s3,
            attendance_status=Attendance.AttendanceStatus.LATE,
            tutor_present=True,
            actual_duration_minutes=90,
            marked_by=tutor_1_user,
        )
        lp3 = LearningProgress.objects.create(
            session=s3,
            topic=topic_weak,
            progress_score=80,
            notes="PRIVATE_SESSION_NOTE_BETA_DO_NOT_EXPORT",
        )
        LearningProgress.objects.filter(pk=lp3.pk).update(
            created_at=max(this_week_past + timedelta(hours=2), s1_start + timedelta(days=2))
        )
        TutorEvaluation.objects.create(session=s3, rating=4, clarity_rating=5, feedback="Nice")

        # Future SCHEDULED session in the current ISO week for tutor_1 (+1.0h weekly_booked_hours)
        # Place it in current ISO week after now if possible, else still inside week
        future_this_week = max(
            now + timedelta(hours=1),
            this_week_past + timedelta(hours=3),
        )
        week_end_kl = datetime.combine(current_monday + timedelta(days=7), time(0, 0), tzinfo=KL_TZ)
        expected_weekly_hours = 1.5
        if future_this_week + timedelta(hours=1) <= week_end_kl:
            _make_session(
                student=student_2,
                tutor=tutor_1,
                subject=subj_fci,
                start_at=future_this_week,
                end_at=future_this_week + timedelta(hours=1),
                session_status=TutoringSession.Status.SCHEDULED,
            )
            expected_weekly_hours = 2.5

        # CANCELLED session for tutor_1 (must be excluded from KPIs & weekly_booked_hours)
        _make_session(
            student=student_1,
            tutor=tutor_1,
            subject=subj_fci,
            start_at=s1_start + timedelta(hours=3),
            session_status=TutoringSession.Status.CANCELLED,
        )

        # Session 4: Different department (Faculty of Management) for tutor_2 (ABSENT)
        s4_start = datetime.combine(prev_monday + timedelta(days=3), time(15, 0), tzinfo=KL_TZ)
        s4 = _make_session(
            student=student_2,
            tutor=tutor_2,
            subject=subj_fob,
            start_at=s4_start,
            session_status=TutoringSession.Status.COMPLETED,
        )
        Attendance.objects.create(
            session=s4,
            attendance_status=Attendance.AttendanceStatus.ABSENT,
            tutor_present=True,
            actual_duration_minutes=None,
            marked_by=tutor_2_user,
        )
        _make_topic(subj_fob, "Regression")  # unused topic
        assert topic_bus.pk is not None

        # 1. Verify unfiltered overview KPIs
        coord_client = _client_for(coordinator)
        res = coord_client.get("/api/analytics/overview/")
        assert res.status_code == status.HTTP_200_OK
        data = res.json()

        # Total past non-cancelled sessions: s1, s2, s3, s4 = 4
        # Attended (PRESENT|LATE AND tutor_present=True): s1, s3 = 2 -> 50.0%
        kpis = data["kpis"]
        assert kpis["total_sessions"] == 4
        assert kpis["completed_sessions"] == 4
        assert kpis["attendance_sample_size"] == 4
        assert kpis["attendance_rate"] == 50.0
        assert kpis["rating_sample_size"] == 2
        assert kpis["avg_rating"] == 4.5
        assert kpis["avg_clarity_rating"] == 4.5
        # Mastery: lp1=60 (delta +60 vs 0% quiz), lp3=80 (delta +20 vs lp1=60)
        assert kpis["avg_mastery_score"] == 70.0
        assert kpis["avg_mastery_delta"] == 40.0

        # Weekly series: 2 distinct ISO weeks (prev_monday & current_monday)
        series_by_week = {row["week_start"]: row for row in data["weekly_series"]}
        assert prev_monday.isoformat() in series_by_week
        assert series_by_week[prev_monday.isoformat()] == {
            "week_start": prev_monday.isoformat(),
            "completed_count": 3,
            "attended_count": 1,
        }
        assert series_by_week[current_monday.isoformat()] == {
            "week_start": current_monday.isoformat(),
            "completed_count": 1,
            "attended_count": 1,
        }

        # Top weak topics: ONLY Graph Traversal (2/2 = 100.0%); BST has 0% weak after retake
        assert data["top_weak_topics"] == [
            {
                "topic_id": topic_weak.pk,
                "topic_name": "Graph Traversal",
                "subject_code": "CSC2104",
                "flagged_percent": 100.0,
                "student_count": 2,
            }
        ]

        # Tutor leaderboard: ONLY active approved tutors (2 tutors; suspended excluded)
        assert len(data["tutor_leaderboard"]) == 2
        lb_first = data["tutor_leaderboard"][0]
        assert lb_first == {
            "tutor_id": tutor_1.user_id,
            "tutor_name": "Aiman Hakim",
            "approved_subjects": ["CSC2104"],
            "completed_sessions": 3,
            "attendance_rate": 66.67,
            "avg_rating": 4.5,
            "avg_clarity_rating": 4.5,
            "review_count": 2,
            "weekly_booked_hours": expected_weekly_hours,
            "max_weekly_hours": 12,
        }
        lb_second = data["tutor_leaderboard"][1]
        assert lb_second["tutor_id"] == tutor_2.user_id
        assert lb_second["approved_subjects"] == ["BUS1010"]
        assert lb_second["completed_sessions"] == 1
        assert lb_second["attendance_rate"] == 0.0
        assert lb_second["review_count"] == 0
        assert lb_second["avg_rating"] is None

        # 2. Verify department & subject filtering
        fci_res = coord_client.get(
            "/api/analytics/overview/?department=faculty%20of%20computing%20and%20informatics"
        )
        assert fci_res.status_code == status.HTTP_200_OK
        assert fci_res.json()["kpis"]["total_sessions"] == 3
        assert len(fci_res.json()["tutor_leaderboard"]) == 1
        assert fci_res.json()["tutor_leaderboard"][0]["tutor_id"] == tutor_1.user_id

        # 3. Verify de-identified CSV export + explicit Accept: text/csv + AuditLog
        csv_res = coord_client.get(
            f"/api/analytics/export.csv?subject_id={subj_fci.pk}",
            HTTP_ACCEPT="text/csv",
        )
        assert csv_res.status_code == status.HTTP_200_OK
        assert csv_res["Content-Type"].startswith("text/csv")
        assert csv_res["Content-Disposition"] == 'attachment; filename="unipeer-analytics.csv"'

        csv_text = csv_res.content.decode("utf-8")
        parsed_rows = list(csv.reader(io.StringIO(csv_text)))
        assert any(row == ["SECTION", "KPI_SUMMARY"] for row in parsed_rows)
        assert any(row == ["SECTION", "TOPIC_PROGRESS_SUMMARY"] for row in parsed_rows)
        assert any(row == ["SECTION", "TUTOR_PERFORMANCE_LEADERBOARD"] for row in parsed_rows)
        assert "CSC2104" in csv_text
        assert "Graph Traversal" in csv_text
        assert "Aiman Hakim" in csv_text

        # Strict UC-17 de-identification assertions: ZERO student PII, emails, notes, or quiz text
        for forbidden_substring in (
            "Confidential Alice Tan",
            "Confidential Bob Lim",
            "secret.student.one@mmu.edu.my",
            "secret.student.two@mmu.edu.my",
            "1229998881",
            "tutor1.private@mmu.edu.my",
            "tutor2.private@mmu.edu.my",
            "PRIVATE_SESSION_NOTE_ALPHA_DO_NOT_EXPORT",
            "PRIVATE_SESSION_NOTE_BETA_DO_NOT_EXPORT",
            "PRIVATE_FEEDBACK_TEXT_DO_NOT_EXPORT",
            "SECRET_QUESTION_TEXT",
            "SECRET_CORRECT_OPTION",
            "SECRET_WRONG_OPTION",
        ):
            assert forbidden_substring not in csv_text

        # Verify NFR-08 atomic AuditLog written with filters & row_count
        export_log = AuditLog.objects.filter(
            action="ANALYTICS_EXPORTED",
            entity_name="AnalyticsReport",
            entity_id="overview_csv",
        ).first()
        assert export_log is not None
        assert export_log.user_id == coordinator.pk
        assert export_log.metadata["filters"]["subject_id"] == subj_fci.pk
        assert export_log.metadata["row_count"] > 0

        # 4. RBAC: Student, Tutor, and Admin get 403 on analytics overview & CSV export
        for forbidden_user in (student_1, tutor_1_user, admin):
            c = _client_for(forbidden_user)
            assert c.get("/api/analytics/overview/").status_code == status.HTTP_403_FORBIDDEN
            assert c.get("/api/analytics/export.csv").status_code == status.HTTP_403_FORBIDDEN

    def test_analytics_overview_has_constant_query_count_no_n_plus_1(
        self, django_assert_num_queries
    ):
        coordinator = _make_user("c_n1@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        subj = _make_subject("CSC2104", "DSA")
        topic = _make_topic(subj, "Trees")
        quiz = DiagnosticQuiz.objects.create(
            subject=subj,
            created_by=coordinator,
            title="N+1 Quiz",
            status=DiagnosticQuiz.Status.PUBLISHED,
        )

        now = timezone.now()
        # Seed 5 tutors and 5 students with sessions, attendance, progress, evaluations, & quizzes
        for idx in range(5):
            st = _make_user(f"s_n1_{idx}@mmu.edu.my", full_name=f"Student {idx}")
            tu, tp = _make_tutor(f"t_n1_{idx}@mmu.edu.my", full_name=f"Tutor {idx}")
            TutorSubjectOffering.objects.create(
                tutor=tp,
                subject=subj,
                achieved_grade=TutorSubjectOffering.AchievedGrade.A,
                approval_status=TutorSubjectOffering.ApprovalStatus.APPROVED,
            )
            _make_quiz_attempt(
                quiz=quiz,
                student=st,
                topic_results=[(topic, idx % 2 == 0)],
                attempted_at=now - timedelta(days=10),
            )
            sess = _make_session(
                student=st,
                tutor=tp,
                subject=subj,
                start_at=now - timedelta(days=idx + 1, hours=2),
                session_status=TutoringSession.Status.COMPLETED,
            )
            Attendance.objects.create(
                session=sess,
                attendance_status=Attendance.AttendanceStatus.PRESENT,
                tutor_present=True,
                actual_duration_minutes=60,
                marked_by=tu,
            )
            LearningProgress.objects.create(
                session=sess,
                topic=topic,
                progress_score=70 + idx,
                notes=f"Session progress {idx}",
            )
            TutorEvaluation.objects.create(session=sess, rating=5, clarity_rating=4)

        # Constant query budget regardless of 5 tutors/students/sessions:
        # 1 session KPI + 1 eval KPI + 1 LP window + 1 quiz baselines + 1 weekly series
        # + 1 weak topics + 1 tutors + 1 offerings prefetch + 1 tutor session agg
        # + 1 tutor eval agg + 1 tutor weekly hours = 11 SQL queries!
        with django_assert_num_queries(11):
            res = _client_for(coordinator).get("/api/analytics/overview/")
        assert res.status_code == status.HTTP_200_OK
        assert res.json()["kpis"]["total_sessions"] == 5
        assert len(res.json()["tutor_leaderboard"]) == 5


# ---------------------------------------------------------------------------
# 6. OpenAPI 3.1 Schema Registration Check
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestProgressOpenApiSchema:
    @override_settings(DEBUG=True)
    def test_progress_and_analytics_paths_in_openapi_schema(self):
        res = APIClient().get("/api/schema/")
        assert res.status_code == status.HTTP_200_OK
        parsed = yaml.safe_load(res.content)
        for expected_path in (
            "/api/sessions/{session_id}/attendance/",
            "/api/sessions/{session_id}/progress/",
            "/api/sessions/{session_id}/evaluate/",
            "/api/progress/summary/",
            "/api/analytics/overview/",
            "/api/analytics/export.csv",
        ):
            assert expected_path in parsed["paths"]
