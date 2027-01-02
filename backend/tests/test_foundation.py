"""Foundation integration tests covering PG 19, btree_gist, constraints, auth, and OpenAPI."""

from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
import yaml
from django.conf import settings
from django.contrib.sessions.models import Session
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.db.models.deletion import ProtectedError
from django.test import override_settings
from django.utils import timezone
from psycopg.errors import ExclusionViolation
from rest_framework import status
from rest_framework.test import APIClient

from apps.accounts.models import AcademicProfile, AuditLog, User
from apps.accounts.services import record_audit_log
from apps.catalog.models import Subject, Topic, TutorProfile, TutorSubjectOffering
from apps.common.exceptions import custom_exception_handler
from apps.diagnostics.models import (
    DiagnosticQuiz,
    QuizAttempt,
    QuizOption,
    QuizQuestion,
)
from apps.progress.models import Attendance, LearningProgress, TutorEvaluation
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


def _make_approved_tutor(email: str, full_name: str = "Tutor User") -> tuple[User, TutorProfile]:
    user = _make_user(
        email,
        full_name=full_name,
        base_role=User.BaseRole.STUDENT,
        tutor_status=User.TutorStatus.APPROVED,
    )
    profile = TutorProfile.objects.create(
        user=user,
        bio="Experienced peer tutor",
        statement="Happy to help peers",
        max_weekly_hours=10,
    )
    return user, profile


def _make_subject_and_topic(
    code: str = "CSC2104",
    title: str = "Data Structures and Algorithms",
    topic_name: str = "Binary Search Trees",
) -> tuple[Subject, Topic]:
    subject = Subject.objects.create(
        code=code,
        title=title,
        department="Faculty of Computing and Informatics",
    )
    topic = Topic.objects.create(
        subject=subject,
        name=topic_name,
        difficulty=Topic.Difficulty.MEDIUM,
    )
    return subject, topic


def _make_session(
    *,
    student: User,
    tutor: TutorProfile,
    subject: Subject,
    start_at: datetime,
    end_at: datetime,
    session_status: str = TutoringSession.Status.SCHEDULED,
) -> TutoringSession:
    req = TutoringRequest.objects.create(
        student=student,
        tutor=tutor,
        subject=subject,
        learning_need="Need help understanding concepts.",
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


# ---------------------------------------------------------------------------
# 1. PostgreSQL 19 & Health Check
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestDatabaseAndHealthCheck:
    def test_postgresql_19_and_btree_gist_installed(self):
        with connection.cursor() as cursor:
            cursor.execute("SELECT version();")
            version_str = cursor.fetchone()[0]
            cursor.execute("SELECT extname FROM pg_extension WHERE extname = 'btree_gist';")
            ext_row = cursor.fetchone()

        assert "PostgreSQL 19" in version_str
        assert ext_row is not None and ext_row[0] == "btree_gist"

    def test_health_check_ok_without_auth(self):
        client = APIClient()
        response = client.get("/api/health/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"status": "ok", "database": "ok"}

    def test_health_check_returns_503_on_database_error(self):
        client = APIClient()
        with patch("apps.common.views.connection.cursor", side_effect=DatabaseError("db down")):
            response = client.get("/api/health/")
        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response.json() == {"status": "error", "database": "unavailable"}


# ---------------------------------------------------------------------------
# 2. Authentication, Session, CSRF, 1h Cookie & Optional Multi-Tab Mode
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestAuthSessionCsrf:
    def test_session_cookie_security_settings(self):
        assert settings.SESSION_COOKIE_HTTPONLY is True
        assert settings.SESSION_COOKIE_AGE == 3600
        assert settings.SESSION_EXPIRE_AT_BROWSER_CLOSE is True
        assert settings.SESSION_COOKIE_SAMESITE == "Lax"
        assert settings.CSRF_COOKIE_SAMESITE == "Lax"

    def test_csrf_enforced_on_register_login_and_logout(self):
        client = APIClient(enforce_csrf_checks=True)

        # Without CSRF token, POST register and login are rejected with 403
        reg_no_csrf = client.post(
            "/api/auth/register/",
            {"email": "nocsrf@mmu.edu.my", "password": TEST_PASSWORD, "full_name": "No CSRF"},
            format="json",
        )
        assert reg_no_csrf.status_code == status.HTTP_403_FORBIDDEN

        login_no_csrf = client.post(
            "/api/auth/login/",
            {"email": "nocsrf@mmu.edu.my", "password": TEST_PASSWORD},
            format="json",
        )
        assert login_no_csrf.status_code == status.HTTP_403_FORBIDDEN

        # Obtain CSRF cookie & token
        csrf_res = client.get("/api/auth/csrf/")
        assert csrf_res.status_code == status.HTTP_200_OK
        csrf_token = csrf_res.json()["csrfToken"]
        assert csrf_token
        assert "csrftoken" in client.cookies

        # Register with CSRF succeeds, creates user + academic profile + audit log
        reg_res = client.post(
            "/api/auth/register/",
            {
                "email": "Alice.Student@MMU.EDU.MY",
                "password": TEST_PASSWORD,
                "full_name": "Alice Student",
                "academic_profile": {
                    "student_id_no": "1231100001",
                    "program": "B.Sc. Computer Science",
                    "year_of_study": 2,
                    "cgpa": "3.75",
                },
            },
            format="json",
            HTTP_X_CSRFTOKEN=csrf_token,
        )
        assert reg_res.status_code == status.HTTP_201_CREATED
        reg_data = reg_res.json()
        assert reg_data["user"]["email"] == "alice.student@mmu.edu.my"
        assert reg_data["user"]["base_role"] == "STUDENT"
        assert reg_data["user"]["tutor_status"] == "NONE"
        assert reg_data["capabilities"]["is_student"] is True
        assert reg_data["capabilities"]["can_apply_tutor"] is True
        assert AuditLog.objects.filter(
            action="USER_REGISTERED",
            entity_name="User",
            entity_id=str(reg_data["user"]["id"]),
        ).exists()

        # Login with CSRF issues HttpOnly session cookie with 1h server-side expiry
        login_res = client.post(
            "/api/auth/login/",
            {"email": "ALICE.STUDENT@mmu.edu.my", "password": TEST_PASSWORD},
            format="json",
            HTTP_X_CSRFTOKEN=csrf_token,
        )
        assert login_res.status_code == status.HTTP_200_OK
        session_cookie = login_res.cookies[settings.SESSION_COOKIE_NAME]
        assert session_cookie["httponly"] is True
        assert session_cookie["samesite"] == "Lax"
        # SESSION_EXPIRE_AT_BROWSER_CLOSE=True produces a session-only cookie (no Max-Age)
        assert session_cookie["max-age"] == ""

        # Verify server-side session lifetime is ~3600 seconds (1h)
        db_session = Session.objects.get(session_key=session_cookie.value)
        remaining_seconds = (db_session.expire_date - timezone.now()).total_seconds()
        assert 3500 <= remaining_seconds <= 3660

        # Refresh CSRF token after login rotation (Django rotates CSRF token on login)
        rotated_csrf = client.cookies["csrftoken"].value

        # /api/auth/me/ returns full profile, capabilities, and badges
        me_res = client.get("/api/auth/me/")
        assert me_res.status_code == status.HTTP_200_OK
        me_data = me_res.json()
        assert me_data["user"]["email"] == "alice.student@mmu.edu.my"
        assert me_data["academic_profile"]["student_id_no"] == "1231100001"
        assert me_data["academic_profile"]["cgpa"] == "3.75"
        assert me_data["tutor_profile"] is None
        assert set(me_data["badges"].keys()) == {
            "pending_incoming_requests",
            "upcoming_sessions",
            "pending_tutor_applications",
            "pending_offering_reviews",
        }

        # Logout without CSRF fails; logout with CSRF flushes session
        logout_no_csrf = client.post("/api/auth/logout/")
        assert logout_no_csrf.status_code == status.HTTP_403_FORBIDDEN

        logout_res = client.post("/api/auth/logout/", HTTP_X_CSRFTOKEN=rotated_csrf)
        assert logout_res.status_code == status.HTTP_204_NO_CONTENT

        # Subsequent /api/auth/me/ is rejected
        me_after_logout = client.get("/api/auth/me/")
        assert me_after_logout.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_login_invalid_credentials_and_inactive_user_return_401_envelope(self):
        inactive = _make_user("inactive@mmu.edu.my", is_active=False)
        client = APIClient()

        bad_res = client.post(
            "/api/auth/login/",
            {"email": "nonexistent@mmu.edu.my", "password": TEST_PASSWORD},
            format="json",
        )
        assert bad_res.status_code == status.HTTP_401_UNAUTHORIZED
        assert bad_res.json()["code"] == "INVALID_CREDENTIALS"
        assert "detail" in bad_res.json()
        assert "errors" in bad_res.json()

        inactive_res = client.post(
            "/api/auth/login/",
            {"email": inactive.email, "password": TEST_PASSWORD},
            format="json",
        )
        assert inactive_res.status_code == status.HTTP_401_UNAUTHORIZED
        assert inactive_res.json()["code"] == "INVALID_CREDENTIALS"

    def test_register_rejects_duplicate_case_insensitive_email_and_student_id(self):
        existing = _make_user("dup@mmu.edu.my")
        AcademicProfile.objects.create(
            user=existing,
            student_id_no="1229990001",
            program="CS",
            year_of_study=1,
            cgpa=Decimal("3.50"),
        )
        client = APIClient()

        dup_email_res = client.post(
            "/api/auth/register/",
            {"email": "DUP@MMU.EDU.MY", "password": TEST_PASSWORD, "full_name": "Dup"},
            format="json",
        )
        assert dup_email_res.status_code == status.HTTP_400_BAD_REQUEST
        assert dup_email_res.json()["code"] == "VALIDATION_ERROR"

        dup_sid_res = client.post(
            "/api/auth/register/",
            {
                "email": "unique@mmu.edu.my",
                "password": TEST_PASSWORD,
                "full_name": "Unique",
                "academic_profile": {
                    "student_id_no": "1229990001",
                    "program": "CS",
                    "year_of_study": 1,
                    "cgpa": "3.10",
                },
            },
            format="json",
        )
        assert dup_sid_res.status_code == status.HTTP_400_BAD_REQUEST
        assert dup_sid_res.json()["code"] == "VALIDATION_ERROR"

    @override_settings(UNIPEER_TAB_TOKEN_MODE="multi")
    def test_optional_multi_tab_token_mode(self):
        user = _make_user("multitab@mmu.edu.my")
        client = APIClient()

        login_res = client.post(
            "/api/auth/login/",
            {"email": user.email, "password": TEST_PASSWORD},
            format="json",
        )
        assert login_res.status_code == status.HTTP_200_OK
        tab_token = login_res.json().get("tab_token")
        assert tab_token

        # Missing header is rejected
        no_token_res = client.get("/api/auth/me/")
        assert no_token_res.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

        # Valid X-Tab-Token succeeds
        with_token_res = client.get("/api/auth/me/", HTTP_X_TAB_TOKEN=tab_token)
        assert with_token_res.status_code == status.HTTP_200_OK
        assert with_token_res.json()["user"]["email"] == user.email


# ---------------------------------------------------------------------------
# 3. PostgreSQL 19 btree_gist ExclusionConstraints
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestBtreeGistExclusionConstraints:
    def test_tutoring_session_tutor_overlap_rejected_and_back_to_back_allowed(self):
        student1 = _make_user("s1@mmu.edu.my")
        student2 = _make_user("s2@mmu.edu.my")
        _, tutor = _make_approved_tutor("t1@mmu.edu.my")
        subject, _ = _make_subject_and_topic()

        base_day = datetime(2027, 2, 10, 14, 0, tzinfo=KL_TZ)
        # First scheduled session: [14:00, 15:00)
        _make_session(
            student=student1,
            tutor=tutor,
            subject=subject,
            start_at=base_day,
            end_at=base_day + timedelta(hours=1),
        )

        # Overlapping session for same tutor [14:30, 15:30) -> excl_tutor_scheduled_overlap
        with pytest.raises(IntegrityError) as exc_info, transaction.atomic():
            _make_session(
                student=student2,
                tutor=tutor,
                subject=subject,
                start_at=base_day + timedelta(minutes=30),
                end_at=base_day + timedelta(minutes=90),
            )
        assert isinstance(exc_info.value.__cause__, ExclusionViolation)
        assert exc_info.value.__cause__.diag.constraint_name == "excl_tutor_scheduled_overlap"

        # Verify custom_exception_handler maps ExclusionViolation -> HTTP 409 SCHEDULING_CONFLICT
        response = custom_exception_handler(exc_info.value, {})
        assert response is not None
        assert response.status_code == status.HTTP_409_CONFLICT
        assert response.data["code"] == "SCHEDULING_CONFLICT"
        assert response.data["errors"]["constraint"] == "excl_tutor_scheduled_overlap"

        # Back-to-back [15:00, 16:00) for SAME tutor & SAME student succeeds ([) half-open range)
        adjacent = _make_session(
            student=student1,
            tutor=tutor,
            subject=subject,
            start_at=base_day + timedelta(hours=1),
            end_at=base_day + timedelta(hours=2),
        )
        assert adjacent.pk is not None

    def test_tutoring_session_student_overlap_rejected_and_cancelled_ignored(self):
        student = _make_user("s_overlap@mmu.edu.my")
        _, tutor1 = _make_approved_tutor("t_overlap1@mmu.edu.my")
        _, tutor2 = _make_approved_tutor("t_overlap2@mmu.edu.my")
        subject, _ = _make_subject_and_topic()

        start = datetime(2027, 2, 11, 10, 0, tzinfo=KL_TZ)
        end = start + timedelta(hours=1)

        s1 = _make_session(
            student=student,
            tutor=tutor1,
            subject=subject,
            start_at=start,
            end_at=end,
            session_status=TutoringSession.Status.SCHEDULED,
        )

        # Overlapping session for same student with diff tutor -> excl_student_scheduled_overlap
        with pytest.raises(IntegrityError) as exc_info, transaction.atomic():
            _make_session(
                student=student,
                tutor=tutor2,
                subject=subject,
                start_at=start + timedelta(minutes=15),
                end_at=end + timedelta(minutes=15),
                session_status=TutoringSession.Status.SCHEDULED,
            )
        assert isinstance(exc_info.value.__cause__, ExclusionViolation)
        assert exc_info.value.__cause__.diag.constraint_name == "excl_student_scheduled_overlap"

        # Cancel s1 -> partial predicate status='SCHEDULED' no longer blocks rebooking the slot
        s1.status = TutoringSession.Status.CANCELLED
        s1.save(update_fields=["status"])

        rebooked = _make_session(
            student=student,
            tutor=tutor1,
            subject=subject,
            start_at=start,
            end_at=end,
            session_status=TutoringSession.Status.SCHEDULED,
        )
        assert rebooked.pk is not None

        # COMPLETED session at the same time also does not block
        rebooked.status = TutoringSession.Status.COMPLETED
        rebooked.save(update_fields=["status"])
        after_completed = _make_session(
            student=student,
            tutor=tutor2,
            subject=subject,
            start_at=start,
            end_at=end,
            session_status=TutoringSession.Status.SCHEDULED,
        )
        assert after_completed.pk is not None

    def test_weekly_class_block_overlap_rejected_and_back_to_back_allowed(self):
        student = _make_user("timetable@mmu.edu.my")
        other = _make_user("other_timetable@mmu.edu.my")

        WeeklyClassBlock.objects.create(
            user=student,
            day_of_week=DayOfWeek.MONDAY,
            start_time=time(9, 0),
            end_time=time(11, 0),
            label="CSC2104 Lecture",
        )

        # Overlapping on same user & day fails
        with pytest.raises(IntegrityError) as exc_info, transaction.atomic():
            WeeklyClassBlock.objects.create(
                user=student,
                day_of_week=DayOfWeek.MONDAY,
                start_time=time(10, 30),
                end_time=time(12, 0),
                label="Overlapping Lab",
            )
        assert isinstance(exc_info.value.__cause__, ExclusionViolation)
        assert exc_info.value.__cause__.diag.constraint_name == "excl_weekly_class_block_overlap"

        # Back-to-back [11:00, 13:00) on same user & day succeeds
        adjacent = WeeklyClassBlock.objects.create(
            user=student,
            day_of_week=DayOfWeek.MONDAY,
            start_time=time(11, 0),
            end_time=time(13, 0),
            label="Adjacent Tutorial",
        )
        assert adjacent.pk is not None

        # Same time on different day or different user succeeds
        diff_day = WeeklyClassBlock.objects.create(
            user=student,
            day_of_week=DayOfWeek.TUESDAY,
            start_time=time(9, 0),
            end_time=time(11, 0),
            label="Tuesday Lecture",
        )
        diff_user = WeeklyClassBlock.objects.create(
            user=other,
            day_of_week=DayOfWeek.MONDAY,
            start_time=time(9, 0),
            end_time=time(11, 0),
            label="Other Student Lecture",
        )
        assert diff_day.pk is not None
        assert diff_user.pk is not None

    def test_tutor_availability_active_overlap_rejected_and_paused_or_adjacent_allowed(self):
        _, tutor = _make_approved_tutor("avail_tutor@mmu.edu.my")

        TutorAvailability.objects.create(
            tutor=tutor,
            day_of_week=DayOfWeek.WEDNESDAY,
            start_time=time(14, 0),
            end_time=time(16, 0),
            is_active=True,
        )

        # Overlapping active window fails
        with pytest.raises(IntegrityError) as exc_info, transaction.atomic():
            TutorAvailability.objects.create(
                tutor=tutor,
                day_of_week=DayOfWeek.WEDNESDAY,
                start_time=time(15, 0),
                end_time=time(17, 0),
                is_active=True,
            )
        assert isinstance(exc_info.value.__cause__, ExclusionViolation)
        assert (
            exc_info.value.__cause__.diag.constraint_name
            == "excl_tutor_availability_active_overlap"
        )

        # Back-to-back active window [16:00, 18:00) succeeds
        adjacent = TutorAvailability.objects.create(
            tutor=tutor,
            day_of_week=DayOfWeek.WEDNESDAY,
            start_time=time(16, 0),
            end_time=time(18, 0),
            is_active=True,
        )
        assert adjacent.pk is not None

        # Paused (is_active=False) window overlapping an active window succeeds
        paused = TutorAvailability.objects.create(
            tutor=tutor,
            day_of_week=DayOfWeek.WEDNESDAY,
            start_time=time(14, 30),
            end_time=time(15, 30),
            is_active=False,
        )
        assert paused.pk is not None


# ---------------------------------------------------------------------------
# 4. Database CheckConstraints, UniqueConstraints & PROTECT Policies
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestDatabaseConstraintsAndProtect:
    def test_user_role_tutor_status_and_case_insensitive_email_constraints(self):
        # Non-student with non-NONE tutor_status violates DB check constraint
        with pytest.raises(IntegrityError), transaction.atomic():
            User.objects.create_user(
                email="badcoord@mmu.edu.my",
                password=TEST_PASSWORD,
                full_name="Bad Coord",
                base_role=User.BaseRole.COORDINATOR,
                tutor_status=User.TutorStatus.APPROVED,
            )

        with pytest.raises(IntegrityError), transaction.atomic():
            User.objects.create_user(
                email="badadmin@mmu.edu.my",
                password=TEST_PASSWORD,
                full_name="Bad Admin",
                base_role=User.BaseRole.ADMIN,
                tutor_status=User.TutorStatus.PENDING,
            )

        # Invalid enum values rejected at DB level
        with pytest.raises(IntegrityError), transaction.atomic():
            User.objects.create_user(
                email="badrole@mmu.edu.my",
                password=TEST_PASSWORD,
                full_name="Bad Role",
                base_role="INVALID_ROLE",
            )

        # Case-insensitive email uniqueness enforced at DB level (bypassing save())
        _make_user("casecheck@mmu.edu.my")
        with pytest.raises(IntegrityError), transaction.atomic():
            User.objects.bulk_create(
                [
                    User(
                        email="CaseCheck@MMU.EDU.MY",
                        full_name="Case Dup",
                        password="!",
                    )
                ]
            )

    def test_academic_profile_cgpa_and_year_constraints(self):
        u_low = _make_user("cgpa_low@mmu.edu.my")
        u_high = _make_user("cgpa_high@mmu.edu.my")
        u_ok0 = _make_user("cgpa_zero@mmu.edu.my")
        u_ok4 = _make_user("cgpa_four@mmu.edu.my")

        with pytest.raises(IntegrityError), transaction.atomic():
            AcademicProfile.objects.create(
                user=u_low,
                student_id_no="SID-LOW",
                program="CS",
                year_of_study=1,
                cgpa=Decimal("-0.01"),
            )

        with pytest.raises(IntegrityError), transaction.atomic():
            AcademicProfile.objects.create(
                user=u_high,
                student_id_no="SID-HIGH",
                program="CS",
                year_of_study=1,
                cgpa=Decimal("4.01"),
            )

        with pytest.raises(IntegrityError), transaction.atomic():
            AcademicProfile.objects.create(
                user=u_low,
                student_id_no="SID-YR0",
                program="CS",
                year_of_study=0,
                cgpa=Decimal("3.00"),
            )

        with pytest.raises(IntegrityError), transaction.atomic():
            AcademicProfile.objects.create(
                user=u_low,
                student_id_no="SID-YR7",
                program="CS",
                year_of_study=7,
                cgpa=Decimal("3.00"),
            )

        # Boundary values 0.00 and 4.00 succeed
        p0 = AcademicProfile.objects.create(
            user=u_ok0,
            student_id_no="SID-ZERO",
            program="CS",
            year_of_study=1,
            cgpa=Decimal("0.00"),
        )
        p4 = AcademicProfile.objects.create(
            user=u_ok4,
            student_id_no="SID-FOUR",
            program="CS",
            year_of_study=6,
            cgpa=Decimal("4.00"),
        )
        assert p0.cgpa == Decimal("0.00")
        assert p4.cgpa == Decimal("4.00")

    def test_scheduling_time_order_and_self_booking_constraints(self):
        tutor_user, tutor_profile = _make_approved_tutor("selfbook@mmu.edu.my")
        subject, _ = _make_subject_and_topic(code="MAT2013", title="Discrete Math")

        # WeeklyClassBlock start_time >= end_time rejected
        with pytest.raises(IntegrityError), transaction.atomic():
            WeeklyClassBlock.objects.create(
                user=tutor_user,
                day_of_week=DayOfWeek.MONDAY,
                start_time=time(11, 0),
                end_time=time(11, 0),
                label="Zero length",
            )

        # TutorAvailability start_time > end_time rejected
        with pytest.raises(IntegrityError), transaction.atomic():
            TutorAvailability.objects.create(
                tutor=tutor_profile,
                day_of_week=DayOfWeek.MONDAY,
                start_time=time(16, 0),
                end_time=time(14, 0),
            )

        # Self-booking on TutoringRequest rejected
        start = datetime(2027, 3, 1, 14, 0, tzinfo=KL_TZ)
        end = start + timedelta(hours=1)
        with pytest.raises(IntegrityError), transaction.atomic():
            TutoringRequest.objects.create(
                student=tutor_user,
                tutor=tutor_profile,
                subject=subject,
                learning_need="Self tutoring",
                requested_start_at=start,
                requested_end_at=end,
                status=TutoringRequest.Status.PENDING,
            )

        # PENDING request without slot rejected
        student = _make_user("req_student@mmu.edu.my")
        with pytest.raises(IntegrityError), transaction.atomic():
            TutoringRequest.objects.create(
                student=student,
                tutor=tutor_profile,
                subject=subject,
                learning_need="Missing slot",
                status=TutoringRequest.Status.PENDING,
            )

        # TutoringSession start_at >= end_at rejected
        valid_req = TutoringRequest.objects.create(
            student=student,
            tutor=tutor_profile,
            subject=subject,
            learning_need="Valid req",
            requested_start_at=start,
            requested_end_at=end,
            status=TutoringRequest.Status.ACCEPTED,
        )
        with pytest.raises(IntegrityError), transaction.atomic():
            TutoringSession.objects.create(
                request=valid_req,
                student=student,
                tutor=tutor_profile,
                start_at=end,
                end_at=start,
                status=TutoringSession.Status.SCHEDULED,
            )

    def test_attendance_duration_constraints(self):
        student = _make_user("att_student@mmu.edu.my")
        tutor_user, tutor_profile = _make_approved_tutor("att_tutor@mmu.edu.my")
        subject, _ = _make_subject_and_topic(code="CDS2215", title="Database Systems II")

        start = datetime(2027, 2, 1, 14, 0, tzinfo=KL_TZ)
        session = _make_session(
            student=student,
            tutor=tutor_profile,
            subject=subject,
            start_at=start,
            end_at=start + timedelta(hours=1),
            session_status=TutoringSession.Status.COMPLETED,
        )

        # Attendance: PRESENT/LATE requires actual_duration_minutes in 1..480 (non-null)
        with pytest.raises(IntegrityError), transaction.atomic():
            Attendance.objects.create(
                session=session,
                attendance_status=Attendance.AttendanceStatus.PRESENT,
                actual_duration_minutes=0,
                marked_by=tutor_user,
            )
        with pytest.raises(IntegrityError), transaction.atomic():
            Attendance.objects.create(
                session=session,
                attendance_status=Attendance.AttendanceStatus.LATE,
                actual_duration_minutes=None,
                marked_by=tutor_user,
            )
        with pytest.raises(IntegrityError), transaction.atomic():
            Attendance.objects.create(
                session=session,
                attendance_status=Attendance.AttendanceStatus.PRESENT,
                actual_duration_minutes=481,
                marked_by=tutor_user,
            )

        # ABSENT allows NULL duration
        att = Attendance.objects.create(
            session=session,
            attendance_status=Attendance.AttendanceStatus.ABSENT,
            actual_duration_minutes=None,
            marked_by=tutor_user,
        )
        assert att.pk is not None

    def test_learning_progress_evaluation_catalog_quiz_and_protect(self):
        student = _make_user("prog_student@mmu.edu.my")
        _, tutor_profile = _make_approved_tutor("prog_tutor@mmu.edu.my")
        coord = _make_user("prog_coord@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        subject, topic = _make_subject_and_topic(code="CDS2214", title="Database Systems")

        start = datetime(2027, 2, 1, 14, 0, tzinfo=KL_TZ)
        session = _make_session(
            student=student,
            tutor=tutor_profile,
            subject=subject,
            start_at=start,
            end_at=start + timedelta(hours=1),
            session_status=TutoringSession.Status.COMPLETED,
        )

        # LearningProgress: score must be 0..100
        with pytest.raises(IntegrityError), transaction.atomic():
            LearningProgress.objects.create(
                session=session,
                topic=topic,
                notes="Too low",
                progress_score=-1,
            )
        with pytest.raises(IntegrityError), transaction.atomic():
            LearningProgress.objects.create(
                session=session,
                topic=topic,
                notes="Too high",
                progress_score=101,
            )

        # TutorEvaluation: rating & clarity_rating must be 1..5
        with pytest.raises(IntegrityError), transaction.atomic():
            TutorEvaluation.objects.create(session=session, rating=0, clarity_rating=4)
        with pytest.raises(IntegrityError), transaction.atomic():
            TutorEvaluation.objects.create(session=session, rating=5, clarity_rating=6)
        ev = TutorEvaluation.objects.create(session=session, rating=5, clarity_rating=4)
        assert ev.pk is not None

        # TutorProfile max_weekly_hours must be 1..20
        _, tutor2 = _make_approved_tutor("hours_tutor@mmu.edu.my")
        with pytest.raises(IntegrityError), transaction.atomic():
            TutorProfile.objects.filter(pk=tutor2.pk).update(max_weekly_hours=21)

        # TutorSubjectOffering grade check
        with pytest.raises(IntegrityError), transaction.atomic():
            TutorSubjectOffering.objects.create(
                tutor=tutor_profile,
                subject=subject,
                achieved_grade="C",
            )

        # QuizOption partial unique constraint: at most 1 is_correct=True per question
        quiz = DiagnosticQuiz.objects.create(
            subject=subject,
            created_by=coord,
            title="DB Quiz",
            status=DiagnosticQuiz.Status.DRAFT,
        )
        question = QuizQuestion.objects.create(
            quiz=quiz,
            topic=topic,
            difficulty=QuizQuestion.Difficulty.EASY,
            position=1,
            question_text="What is SQL?",
        )
        QuizOption.objects.create(
            question=question,
            position=1,
            option_text="Structured Query Language",
            is_correct=True,
        )
        QuizOption.objects.create(
            question=question,
            position=2,
            option_text="Simple Queue List",
            is_correct=False,
        )
        QuizOption.objects.create(
            question=question,
            position=3,
            option_text="System Query Link",
            is_correct=False,
        )
        with pytest.raises(IntegrityError), transaction.atomic():
            QuizOption.objects.create(
                question=question,
                position=4,
                option_text="Duplicate correct option",
                is_correct=True,
            )

        # QuizAttempt score must be 0..100
        with pytest.raises(IntegrityError), transaction.atomic():
            QuizAttempt.objects.create(quiz=quiz, student=student, score=Decimal("100.01"))

        # PROTECT policy on historical Subject referenced by Topic/Request/Quiz
        with pytest.raises(ProtectedError) as prot_exc:
            subject.delete()
        prot_resp = custom_exception_handler(prot_exc.value, {})
        assert prot_resp is not None
        assert prot_resp.status_code == status.HTTP_409_CONFLICT
        assert prot_resp.data["code"] == "RESOURCE_IN_USE"


# ---------------------------------------------------------------------------
# 5. AuditLog Append-Only Immutability
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestAuditLogImmutability:
    def test_audit_log_blocks_update_delete_and_bulk_mutations(self):
        actor = _make_user("auditor@mmu.edu.my", base_role=User.BaseRole.ADMIN)
        log = record_audit_log(
            user=actor,
            action="TEST_ACTION",
            entity_name="User",
            entity_id=actor.pk,
            summary="Initial immutable log entry",
            metadata={"before": None, "after": {"active": True}},
        )
        assert log.pk is not None

        # Instance save (update) blocked
        log.summary = "Tampered summary"
        with pytest.raises(PermissionDenied):
            log.save()

        # Instance delete blocked
        with pytest.raises(PermissionDenied):
            log.delete()

        # QuerySet bulk update blocked
        with pytest.raises(PermissionDenied):
            AuditLog.objects.filter(pk=log.pk).update(summary="Bulk tampered")

        # QuerySet bulk delete blocked
        with pytest.raises(PermissionDenied):
            AuditLog.objects.filter(pk=log.pk).delete()

        # QuerySet bulk_update blocked
        with pytest.raises(PermissionDenied):
            AuditLog.objects.bulk_update([log], ["summary"])

        # Deleting a referenced User is blocked by PROTECT
        with pytest.raises(ProtectedError):
            actor.delete()

        # Original row remains intact
        fresh = AuditLog.objects.get(pk=log.pk)
        assert fresh.summary == "Initial immutable log entry"


# ---------------------------------------------------------------------------
# 6. OpenAPI 3.1 Schema & Demo Seeder Idempotency
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestOpenApiAndSeeder:
    @override_settings(DEBUG=True)
    def test_openapi_schema_and_swagger_ui_in_debug(self):
        client = APIClient()
        schema_res = client.get("/api/schema/")
        assert schema_res.status_code == status.HTTP_200_OK

        parsed = yaml.safe_load(schema_res.content)
        assert parsed["openapi"].startswith("3.1")
        assert parsed["info"]["title"] == "UniPeer API"
        for expected_path in (
            "/api/health/",
            "/api/auth/csrf/",
            "/api/auth/register/",
            "/api/auth/login/",
            "/api/auth/logout/",
            "/api/auth/me/",
        ):
            assert expected_path in parsed["paths"]

        docs_res = client.get("/api/docs/")
        assert docs_res.status_code == status.HTTP_200_OK

    @override_settings(DEBUG=False)
    def test_openapi_schema_requires_auth_when_debug_false(self):
        client = APIClient()
        anon_res = client.get("/api/schema/")
        assert anon_res.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

        user = _make_user("schema_reader@mmu.edu.my")
        client.force_authenticate(user=user)
        auth_res = client.get("/api/schema/")
        assert auth_res.status_code == status.HTTP_200_OK

    def test_seed_demo_data_is_idempotent(self):
        call_command("seed_demo_data")
        first_counts = {
            "users": User.objects.count(),
            "subjects": Subject.objects.count(),
            "topics": Topic.objects.count(),
            "offerings": TutorSubjectOffering.objects.count(),
            "blocks": WeeklyClassBlock.objects.count(),
            "availability": TutorAvailability.objects.count(),
            "quizzes": DiagnosticQuiz.objects.count(),
            "attempts": QuizAttempt.objects.count(),
            "requests": TutoringRequest.objects.count(),
            "sessions": TutoringSession.objects.count(),
            "audit_logs": AuditLog.objects.count(),
        }

        call_command("seed_demo_data")
        second_counts = {
            "users": User.objects.count(),
            "subjects": Subject.objects.count(),
            "topics": Topic.objects.count(),
            "offerings": TutorSubjectOffering.objects.count(),
            "blocks": WeeklyClassBlock.objects.count(),
            "availability": TutorAvailability.objects.count(),
            "quizzes": DiagnosticQuiz.objects.count(),
            "attempts": QuizAttempt.objects.count(),
            "requests": TutoringRequest.objects.count(),
            "sessions": TutoringSession.objects.count(),
            "audit_logs": AuditLog.objects.count(),
        }

        assert first_counts == second_counts
        assert first_counts["users"] == 4
        assert set(Subject.objects.values_list("code", flat=True)) == {
            "CSC2104",
            "CDS2214",
            "CSE6214",
            "MAT2013",
        }
