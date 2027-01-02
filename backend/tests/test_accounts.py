"""Tests for accounts profile CRUD, live /auth/me dashboard badges, and System Admin APIs."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
import yaml
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from apps.accounts.models import AcademicProfile, AuditLog, User
from apps.accounts.services import admin_update_user, record_audit_log
from apps.catalog.models import Subject, Topic, TutorProfile, TutorSubjectOffering
from apps.common.exceptions import DomainValidationError
from apps.progress.models import TutorEvaluation
from apps.scheduling.models import TutoringRequest, TutoringSession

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


def _make_approved_tutor(
    email: str,
    full_name: str = "Approved Tutor",
) -> tuple[User, TutorProfile]:
    user = _make_user(
        email,
        full_name=full_name,
        base_role=User.BaseRole.STUDENT,
        tutor_status=User.TutorStatus.APPROVED,
    )
    profile = TutorProfile.objects.create(
        user=user,
        bio="Peer tutor bio",
        statement="Peer tutor statement",
        max_weekly_hours=8,
    )
    return user, profile


def _make_subject(code: str = "CSC2104", title: str = "Data Structures") -> Subject:
    return Subject.objects.create(
        code=code,
        title=title,
        department="Faculty of Computing and Informatics",
    )


def _make_session(
    *,
    student: User,
    tutor: TutorProfile,
    subject: Subject,
    start_at,
    end_at,
    session_status: str = TutoringSession.Status.SCHEDULED,
) -> TutoringSession:
    req = TutoringRequest.objects.create(
        student=student,
        tutor=tutor,
        subject=subject,
        learning_need="Need assistance with course topic.",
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
# 1. Self-Service Profile CRUD (/api/profile/)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestProfileEndpoints:
    def test_profile_requires_authentication(self):
        client = APIClient()
        get_res = client.get("/api/profile/")
        patch_res = client.patch("/api/profile/", {"full_name": "Anon"}, format="json")
        assert get_res.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN)
        assert patch_res.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN)

    def test_profile_read_and_upsert_lifecycle(self, django_assert_num_queries):
        student = _make_user("profile_student@mmu.edu.my", full_name="Original Name")
        client = APIClient()
        client.force_authenticate(user=student)

        # GET without AcademicProfile returns academic_profile=None in 1 query
        with django_assert_num_queries(1):
            get_res = client.get("/api/profile/")
        assert get_res.status_code == status.HTTP_200_OK
        data = get_res.json()
        assert data["email"] == student.email
        assert data["full_name"] == "Original Name"
        assert data["academic_profile"] is None

        # PATCH full_name only works without creating AcademicProfile
        name_res = client.patch(
            "/api/profile/",
            {"full_name": "  Updated Student Name  "},
            format="json",
        )
        assert name_res.status_code == status.HTTP_200_OK
        assert name_res.json()["full_name"] == "Updated Student Name"
        assert name_res.json()["academic_profile"] is None

        # Partial AcademicProfile create (missing required fields) returns 400
        incomplete_res = client.patch(
            "/api/profile/",
            {"academic_profile": {"cgpa": "3.50"}},
            format="json",
        )
        assert incomplete_res.status_code == status.HTTP_400_BAD_REQUEST
        assert incomplete_res.json()["code"] == "VALIDATION_ERROR"
        for missing_field in ("student_id_no", "program", "year_of_study"):
            assert missing_field in incomplete_res.json()["errors"]["academic_profile"]

        # Upsert AcademicProfile (create) with boundary CGPA 0.00
        create_res = client.patch(
            "/api/profile/",
            {
                "full_name": "Aisyah Rahman",
                "academic_profile": {
                    "student_id_no": "1231105501",
                    "program": "B.Sc. Computer Science",
                    "year_of_study": 1,
                    "cgpa": "0.00",
                },
            },
            format="json",
        )
        assert create_res.status_code == status.HTTP_200_OK
        created_data = create_res.json()
        assert created_data["full_name"] == "Aisyah Rahman"
        assert created_data["academic_profile"]["student_id_no"] == "1231105501"
        assert created_data["academic_profile"]["program"] == "B.Sc. Computer Science"
        assert created_data["academic_profile"]["year_of_study"] == 1
        assert created_data["academic_profile"]["cgpa"] == "0.00"

        # Partial PATCH updates only specified AcademicProfile fields & allows keeping own ID
        partial_res = client.patch(
            "/api/profile/",
            {
                "academic_profile": {
                    "student_id_no": "1231105501",
                    "year_of_study": 6,
                    "cgpa": "4.00",
                }
            },
            format="json",
        )
        assert partial_res.status_code == status.HTTP_200_OK
        updated_profile = partial_res.json()["academic_profile"]
        assert updated_profile["student_id_no"] == "1231105501"
        assert updated_profile["program"] == "B.Sc. Computer Science"
        assert updated_profile["year_of_study"] == 6
        assert updated_profile["cgpa"] == "4.00"

        # Subsequent GET with AcademicProfile still executes 1 query
        with django_assert_num_queries(1):
            final_get = client.get("/api/profile/")
        assert final_get.status_code == status.HTTP_200_OK
        assert final_get.json()["academic_profile"]["cgpa"] == "4.00"

    def test_profile_validation_errors_and_duplicate_student_id(self):
        other = _make_user("other_sid@mmu.edu.my")
        AcademicProfile.objects.create(
            user=other,
            student_id_no="1220009999",
            program="Software Engineering",
            year_of_study=2,
            cgpa=Decimal("3.40"),
        )
        student = _make_user("dup_sid@mmu.edu.my")
        client = APIClient()
        client.force_authenticate(user=student)

        # Duplicate student_id_no -> clean 400
        dup_res = client.patch(
            "/api/profile/",
            {
                "academic_profile": {
                    "student_id_no": "1220009999",
                    "program": "CS",
                    "year_of_study": 2,
                    "cgpa": "3.20",
                }
            },
            format="json",
        )
        assert dup_res.status_code == status.HTTP_400_BAD_REQUEST
        assert dup_res.json()["code"] == "VALIDATION_ERROR"
        assert "student_id_no" in dup_res.json()["errors"]["academic_profile"]

        # CGPA out of bounds (NFR-07)
        for bad_cgpa in ("-0.01", "4.01"):
            bad_res = client.patch(
                "/api/profile/",
                {
                    "academic_profile": {
                        "student_id_no": "1220008888",
                        "program": "CS",
                        "year_of_study": 2,
                        "cgpa": bad_cgpa,
                    }
                },
                format="json",
            )
            assert bad_res.status_code == status.HTTP_400_BAD_REQUEST
            assert "cgpa" in bad_res.json()["errors"]["academic_profile"]

        # Year of study out of bounds
        for bad_year in (0, 7):
            year_res = client.patch(
                "/api/profile/",
                {
                    "academic_profile": {
                        "student_id_no": "1220008888",
                        "program": "CS",
                        "year_of_study": bad_year,
                        "cgpa": "3.00",
                    }
                },
                format="json",
            )
            assert year_res.status_code == status.HTTP_400_BAD_REQUEST
            assert "year_of_study" in year_res.json()["errors"]["academic_profile"]

        # Blank full_name rejected
        blank_res = client.patch("/api/profile/", {"full_name": "   "}, format="json")
        assert blank_res.status_code == status.HTTP_400_BAD_REQUEST

    def test_profile_patch_cannot_escalate_role_or_status(self):
        student = _make_user("no_escalate@mmu.edu.my", full_name="Regular Student")
        client = APIClient()
        client.force_authenticate(user=student)

        res = client.patch(
            "/api/profile/",
            {
                "full_name": "Still Student",
                "base_role": User.BaseRole.ADMIN,
                "tutor_status": User.TutorStatus.APPROVED,
                "is_active": False,
                "email": "hijack@mmu.edu.my",
            },
            format="json",
        )
        assert res.status_code == status.HTTP_200_OK
        student.refresh_from_db()
        assert student.full_name == "Still Student"
        assert student.base_role == User.BaseRole.STUDENT
        assert student.tutor_status == User.TutorStatus.NONE
        assert student.is_active is True
        assert student.email == "no_escalate@mmu.edu.my"


# ---------------------------------------------------------------------------
# 2. Live Dashboard Badges on GET /api/auth/me/
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestAuthMeDashboardBadges:
    def test_student_dashboard_badges_and_weak_topics_selector(self, django_assert_num_queries):
        student = _make_user("badge_student@mmu.edu.my", full_name="Badge Student")
        _, tutor = _make_approved_tutor("badge_tutor@mmu.edu.my")
        subject = _make_subject(code="CSC2104")
        topic = Topic.objects.create(subject=subject, name="Graphs")
        now = timezone.now()

        # 2 upcoming SCHEDULED sessions for student
        _make_session(
            student=student,
            tutor=tutor,
            subject=subject,
            start_at=now + timedelta(days=1),
            end_at=now + timedelta(days=1, hours=1),
            session_status=TutoringSession.Status.SCHEDULED,
        )
        _make_session(
            student=student,
            tutor=tutor,
            subject=subject,
            start_at=now + timedelta(days=2),
            end_at=now + timedelta(days=2, hours=1),
            session_status=TutoringSession.Status.SCHEDULED,
        )
        # Past SCHEDULED session and future CANCELLED session (must NOT count)
        _make_session(
            student=student,
            tutor=tutor,
            subject=subject,
            start_at=now - timedelta(days=2),
            end_at=now - timedelta(days=2) + timedelta(hours=1),
            session_status=TutoringSession.Status.SCHEDULED,
        )
        _make_session(
            student=student,
            tutor=tutor,
            subject=subject,
            start_at=now + timedelta(days=3),
            end_at=now + timedelta(days=3, hours=1),
            session_status=TutoringSession.Status.CANCELLED,
        )

        # 2 COMPLETED sessions: 1 unrated, 1 already rated
        _make_session(
            student=student,
            tutor=tutor,
            subject=subject,
            start_at=now - timedelta(days=5),
            end_at=now - timedelta(days=5) + timedelta(hours=1),
            session_status=TutoringSession.Status.COMPLETED,
        )
        rated_session = _make_session(
            student=student,
            tutor=tutor,
            subject=subject,
            start_at=now - timedelta(days=4),
            end_at=now - timedelta(days=4) + timedelta(hours=1),
            session_status=TutoringSession.Status.COMPLETED,
        )
        TutorEvaluation.objects.create(session=rated_session, rating=5, clarity_rating=5)

        # 1 PENDING request + 1 OPEN + 1 DECLINED (only PENDING counts)
        TutoringRequest.objects.create(
            student=student,
            tutor=tutor,
            subject=subject,
            topic=topic,
            learning_need="Pending booking",
            requested_start_at=now + timedelta(days=4),
            requested_end_at=now + timedelta(days=4, hours=1),
            status=TutoringRequest.Status.PENDING,
        )
        TutoringRequest.objects.create(
            student=student,
            tutor=None,
            subject=subject,
            learning_need="Open support request",
            status=TutoringRequest.Status.OPEN,
        )
        TutoringRequest.objects.create(
            student=student,
            tutor=tutor,
            subject=subject,
            learning_need="Declined request",
            requested_start_at=now + timedelta(days=5),
            requested_end_at=now + timedelta(days=5, hours=1),
            status=TutoringRequest.Status.DECLINED,
        )

        client = APIClient()
        client.force_authenticate(user=student)

        # Real get_student_weak_topics runs 1 DISTINCT ON query -> 4 constant queries total
        with django_assert_num_queries(4):
            res = client.get("/api/auth/me/")
        assert res.status_code == status.HTTP_200_OK
        body = res.json()
        assert body["dashboard_badges"] == {
            "upcoming_sessions": 2,
            "pending_requests": 1,
            "unrated_completed_sessions": 1,
            "weak_topics": 0,
            "incoming_requests": 0,
            "tutor_upcoming_sessions": 0,
            "pending_tutor_applications": 0,
            "pending_subject_offerings": 0,
        }

        # Verify apps.diagnostics.selectors.get_student_weak_topics(user.id) integration
        mocked_topics = [
            {
                "topic_id": 1,
                "topic_name": "Graphs",
                "subject_id": subject.pk,
                "subject_code": "CSC2104",
                "accuracy": 40.0,
                "classification": "WEAK",
            },
            {
                "topic_id": 2,
                "topic_name": "Trees",
                "subject_id": subject.pk,
                "subject_code": "CSC2104",
                "accuracy": 55.0,
                "classification": "WEAK",
            },
            {
                "topic_id": 3,
                "topic_name": "Hashing",
                "subject_id": subject.pk,
                "subject_code": "CSC2104",
                "accuracy": 90.0,
                "classification": "STRONG",
            },
        ]
        with patch(
            "apps.diagnostics.selectors.get_student_weak_topics",
            return_value=mocked_topics,
        ) as mock_selector:
            res_with_weak = client.get("/api/auth/me/")
        mock_selector.assert_called_once_with(student.pk)
        assert res_with_weak.status_code == status.HTTP_200_OK
        assert res_with_weak.json()["dashboard_badges"]["weak_topics"] == 2

    def test_approved_tutor_dashboard_badges_separate_student_and_tutor_counts(
        self, django_assert_num_queries
    ):
        tutor_user, tutor_profile = _make_approved_tutor("dual_tutor@mmu.edu.my")
        _, other_tutor = _make_approved_tutor("other_tutor@mmu.edu.my")
        student_a = _make_user("student_a@mmu.edu.my")
        student_b = _make_user("student_b@mmu.edu.my")
        subject = _make_subject(code="CDS2214", title="Database Systems")
        now = timezone.now()

        # Tutor has 2 upcoming sessions AS TUTOR
        _make_session(
            student=student_a,
            tutor=tutor_profile,
            subject=subject,
            start_at=now + timedelta(days=1),
            end_at=now + timedelta(days=1, hours=1),
        )
        _make_session(
            student=student_b,
            tutor=tutor_profile,
            subject=subject,
            start_at=now + timedelta(days=2),
            end_at=now + timedelta(days=2, hours=1),
        )
        # Tutor ALSO has 1 upcoming session AS STUDENT with another tutor
        _make_session(
            student=tutor_user,
            tutor=other_tutor,
            subject=subject,
            start_at=now + timedelta(days=3),
            end_at=now + timedelta(days=3, hours=1),
        )
        # Tutor has 2 PENDING incoming requests and 1 outgoing PENDING request
        for offset, requester in ((4, student_a), (5, student_b)):
            TutoringRequest.objects.create(
                student=requester,
                tutor=tutor_profile,
                subject=subject,
                learning_need="Incoming request",
                requested_start_at=now + timedelta(days=offset),
                requested_end_at=now + timedelta(days=offset, hours=1),
                status=TutoringRequest.Status.PENDING,
            )
        TutoringRequest.objects.create(
            student=tutor_user,
            tutor=other_tutor,
            subject=subject,
            learning_need="Outgoing request",
            requested_start_at=now + timedelta(days=6),
            requested_end_at=now + timedelta(days=6, hours=1),
            status=TutoringRequest.Status.PENDING,
        )

        client = APIClient()
        client.force_authenticate(user=tutor_user)
        # Real get_student_weak_topics runs 1 DISTINCT ON query -> 4 constant queries total
        with django_assert_num_queries(4):
            res = client.get("/api/auth/me/")
        assert res.status_code == status.HTTP_200_OK
        badges = res.json()["dashboard_badges"]
        assert badges["upcoming_sessions"] == 1
        assert badges["pending_requests"] == 1
        assert badges["tutor_upcoming_sessions"] == 2
        assert badges["incoming_requests"] == 2
        assert badges["pending_tutor_applications"] == 0
        assert badges["pending_subject_offerings"] == 0

    def test_coordinator_and_admin_dashboard_badges(self, django_assert_num_queries):
        coord = _make_user("coord_badge@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        admin = _make_user("admin_badge@mmu.edu.my", base_role=User.BaseRole.ADMIN)
        _make_user(
            "pending_app_1@mmu.edu.my",
            base_role=User.BaseRole.STUDENT,
            tutor_status=User.TutorStatus.PENDING,
        )
        _make_user(
            "pending_app_2@mmu.edu.my",
            base_role=User.BaseRole.STUDENT,
            tutor_status=User.TutorStatus.PENDING,
        )
        _, approved_tutor = _make_approved_tutor("approved_for_off@mmu.edu.my")
        subj1 = _make_subject(code="MAT2013", title="Discrete Math")
        subj2 = _make_subject(code="CSE6214", title="Software Engineering")
        TutorSubjectOffering.objects.create(
            tutor=approved_tutor,
            subject=subj1,
            achieved_grade=TutorSubjectOffering.AchievedGrade.A,
            approval_status=TutorSubjectOffering.ApprovalStatus.PENDING,
        )
        TutorSubjectOffering.objects.create(
            tutor=approved_tutor,
            subject=subj2,
            achieved_grade=TutorSubjectOffering.AchievedGrade.A_PLUS,
            approval_status=TutorSubjectOffering.ApprovalStatus.APPROVED,
        )

        client = APIClient()
        client.force_authenticate(user=coord)
        with django_assert_num_queries(4):
            coord_res = client.get("/api/auth/me/")
        assert coord_res.status_code == status.HTTP_200_OK
        assert coord_res.json()["dashboard_badges"] == {
            "upcoming_sessions": 0,
            "pending_requests": 0,
            "unrated_completed_sessions": 0,
            "weak_topics": 0,
            "incoming_requests": 0,
            "tutor_upcoming_sessions": 0,
            "pending_tutor_applications": 2,
            "pending_subject_offerings": 1,
        }

        client.force_authenticate(user=admin)
        with django_assert_num_queries(3):
            admin_res = client.get("/api/auth/me/")
        assert admin_res.status_code == status.HTTP_200_OK
        assert admin_res.json()["dashboard_badges"] == {
            "upcoming_sessions": 0,
            "pending_requests": 0,
            "unrated_completed_sessions": 0,
            "weak_topics": 0,
            "incoming_requests": 0,
            "tutor_upcoming_sessions": 0,
            "pending_tutor_applications": 2,
            "pending_subject_offerings": 1,
        }


# ---------------------------------------------------------------------------
# 3. System Admin RBAC Matrix
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestSystemAdminRBAC:
    def test_only_active_system_admin_can_access_admin_endpoints(self):
        student = _make_user("rbac_student@mmu.edu.my")
        tutor, _ = _make_approved_tutor("rbac_tutor@mmu.edu.my")
        coord = _make_user("rbac_coord@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        inactive_admin = _make_user(
            "rbac_inactive_admin@mmu.edu.my",
            base_role=User.BaseRole.ADMIN,
            is_active=False,
        )
        active_admin = _make_user("rbac_active_admin@mmu.edu.my", base_role=User.BaseRole.ADMIN)

        endpoints = [
            ("get", "/api/admin/users/", None),
            (
                "post",
                "/api/admin/users/",
                {
                    "email": "blocked@mmu.edu.my",
                    "password": TEST_PASSWORD,
                    "full_name": "Blocked",
                },
            ),
            ("get", f"/api/admin/users/{student.pk}/", None),
            ("patch", f"/api/admin/users/{student.pk}/", {"full_name": "Blocked"}),
            ("get", "/api/admin/audit-logs/", None),
        ]

        # Anonymous user rejected
        anon_client = APIClient()
        for method, url, payload in endpoints:
            res = getattr(anon_client, method)(url, payload, format="json")
            assert res.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN)

        # Student, Approved Tutor, Coordinator, and Inactive Admin all rejected with 403
        for actor in (student, tutor, coord, inactive_admin):
            client = APIClient()
            client.force_authenticate(user=actor)
            for method, url, payload in endpoints:
                res = getattr(client, method)(url, payload, format="json")
                assert res.status_code == status.HTTP_403_FORBIDDEN

        # Active Admin allowed
        admin_client = APIClient()
        admin_client.force_authenticate(user=active_admin)
        assert admin_client.get("/api/admin/users/").status_code == status.HTTP_200_OK
        assert (
            admin_client.get(f"/api/admin/users/{student.pk}/").status_code == status.HTTP_200_OK
        )
        assert admin_client.get("/api/admin/audit-logs/").status_code == status.HTTP_200_OK


# ---------------------------------------------------------------------------
# 4. System Admin User Directory & Account Creation (/api/admin/users/)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestAdminUsersListAndCreate:
    def test_admin_user_directory_pagination_filters_search_and_no_n_plus_one(
        self, django_assert_num_queries
    ):
        admin = _make_user("dir_admin@mmu.edu.my", full_name="Dir Admin", base_role="ADMIN")
        coord = _make_user(
            "dir_coord@mmu.edu.my",
            full_name="Dr. Farah Coord",
            base_role=User.BaseRole.COORDINATOR,
        )
        tutor_user, _ = _make_approved_tutor("dir_tutor@mmu.edu.my", full_name="Aiman Peer Tutor")
        AcademicProfile.objects.create(
            user=tutor_user,
            student_id_no="1219901001",
            program="Computer Science",
            year_of_study=3,
            cgpa=Decimal("3.85"),
        )
        student_active = _make_user(
            "dir_student1@mmu.edu.my",
            full_name="Mei Ling Tan",
            base_role=User.BaseRole.STUDENT,
            tutor_status=User.TutorStatus.PENDING,
        )
        AcademicProfile.objects.create(
            user=student_active,
            student_id_no="1228802002",
            program="Software Engineering",
            year_of_study=2,
            cgpa=Decimal("3.40"),
        )
        student_inactive = _make_user(
            "dir_inactive@mmu.edu.my",
            full_name="Inactive Student",
            base_role=User.BaseRole.STUDENT,
            tutor_status=User.TutorStatus.SUSPENDED,
            is_active=False,
        )
        for idx in range(4):
            u = _make_user(f"extra_{idx}@mmu.edu.my", full_name=f"Extra User {idx}")
            AcademicProfile.objects.create(
                user=u,
                student_id_no=f"123000000{idx}",
                program="Data Science",
                year_of_study=1,
                cgpa=Decimal("3.10"),
            )

        client = APIClient()
        client.force_authenticate(user=admin)

        # Constant 2 queries (COUNT + single select_related JOIN) regardless of user count
        with django_assert_num_queries(2):
            list_res = client.get("/api/admin/users/?page_size=5")
        assert list_res.status_code == status.HTTP_200_OK
        payload = list_res.json()
        assert payload["count"] == 9
        assert len(payload["results"]) == 5
        assert payload["next"] is not None

        # Search by student_id_no
        sid_res = client.get("/api/admin/users/?search=1228802002")
        assert sid_res.status_code == status.HTTP_200_OK
        assert [u["id"] for u in sid_res.json()["results"]] == [student_active.pk]
        assert sid_res.json()["results"][0]["academic_profile"]["student_id_no"] == "1228802002"

        # Search by full_name
        name_res = client.get("/api/admin/users/?search=Aiman")
        assert [u["id"] for u in name_res.json()["results"]] == [tutor_user.pk]
        assert name_res.json()["results"][0]["tutor_profile"]["max_weekly_hours"] == 8

        # Search by email
        email_res = client.get("/api/admin/users/?search=dir_coord@mmu.edu.my")
        assert [u["id"] for u in email_res.json()["results"]] == [coord.pk]

        # Filter by base_role, tutor_status, is_active
        role_res = client.get("/api/admin/users/?base_role=COORDINATOR")
        assert [u["id"] for u in role_res.json()["results"]] == [coord.pk]

        tutor_status_res = client.get("/api/admin/users/?tutor_status=APPROVED")
        assert [u["id"] for u in tutor_status_res.json()["results"]] == [tutor_user.pk]

        inactive_res = client.get("/api/admin/users/?is_active=false")
        assert [u["id"] for u in inactive_res.json()["results"]] == [student_inactive.pk]

        # Invalid choice filter -> 400
        bad_filter = client.get("/api/admin/users/?base_role=SUPERHERO")
        assert bad_filter.status_code == status.HTTP_400_BAD_REQUEST

    def test_admin_create_user_validation_auto_tutor_profile_and_audit_log(self):
        admin = _make_user("creator_admin@mmu.edu.my", base_role=User.BaseRole.ADMIN)
        client = APIClient()
        client.force_authenticate(user=admin)

        # Create COORDINATOR account
        coord_res = client.post(
            "/api/admin/users/",
            {
                "email": "New.Coord@MMU.EDU.MY",
                "password": TEST_PASSWORD,
                "full_name": "  New Coordinator  ",
                "base_role": User.BaseRole.COORDINATOR,
                "tutor_status": User.TutorStatus.NONE,
            },
            format="json",
        )
        assert coord_res.status_code == status.HTTP_201_CREATED
        coord_data = coord_res.json()
        assert coord_data["email"] == "new.coord@mmu.edu.my"
        assert coord_data["full_name"] == "New Coordinator"
        assert coord_data["base_role"] == User.BaseRole.COORDINATOR
        assert coord_data["tutor_profile"] is None

        # Verify USER_CREATED AuditLog
        coord_log = AuditLog.objects.get(
            action="USER_CREATED",
            entity_name="User",
            entity_id=str(coord_data["id"]),
        )
        assert coord_log.user_id == admin.pk
        assert coord_log.metadata["before"] is None
        assert coord_log.metadata["after"]["email"] == "new.coord@mmu.edu.my"
        assert coord_log.metadata["auto_provisioned_tutor_profile"] is False

        # Verify created coordinator can log in with provided password
        login_client = APIClient()
        login_res = login_client.post(
            "/api/auth/login/",
            {"email": "new.coord@mmu.edu.my", "password": TEST_PASSWORD},
            format="json",
        )
        assert login_res.status_code == status.HTTP_200_OK

        # Create STUDENT with tutor_status=APPROVED -> auto-provisions TutorProfile(hours=4)
        tutor_res = client.post(
            "/api/admin/users/",
            {
                "email": "instant.tutor@mmu.edu.my",
                "password": TEST_PASSWORD,
                "full_name": "Instant Tutor",
                "base_role": User.BaseRole.STUDENT,
                "tutor_status": User.TutorStatus.APPROVED,
            },
            format="json",
        )
        assert tutor_res.status_code == status.HTTP_201_CREATED
        tutor_data = tutor_res.json()
        assert tutor_data["tutor_status"] == User.TutorStatus.APPROVED
        assert tutor_data["tutor_profile"] is not None
        assert tutor_data["tutor_profile"]["max_weekly_hours"] == 4
        assert tutor_data["tutor_profile"]["approved_by_id"] == admin.pk
        assert tutor_data["tutor_profile"]["approved_at"] is not None

        tutor_log = AuditLog.objects.get(
            action="USER_CREATED",
            entity_name="User",
            entity_id=str(tutor_data["id"]),
        )
        assert tutor_log.metadata["auto_provisioned_tutor_profile"] is True

        # Reject duplicate case-insensitive email -> 400
        dup_res = client.post(
            "/api/admin/users/",
            {
                "email": "NEW.COORD@mmu.edu.my",
                "password": TEST_PASSWORD,
                "full_name": "Duplicate",
            },
            format="json",
        )
        assert dup_res.status_code == status.HTTP_400_BAD_REQUEST
        assert "email" in dup_res.json()["errors"]

        # Reject weak/common/numeric password -> 400
        weak_pw_res = client.post(
            "/api/admin/users/",
            {
                "email": "weakpw@mmu.edu.my",
                "password": "password123",
                "full_name": "Weak PW",
            },
            format="json",
        )
        assert weak_pw_res.status_code == status.HTTP_400_BAD_REQUEST
        assert "password" in weak_pw_res.json()["errors"]

        # Reject non-STUDENT with non-NONE tutor_status -> 400
        invalid_combo_res = client.post(
            "/api/admin/users/",
            {
                "email": "badcombo@mmu.edu.my",
                "password": TEST_PASSWORD,
                "full_name": "Bad Combo",
                "base_role": User.BaseRole.ADMIN,
                "tutor_status": User.TutorStatus.APPROVED,
            },
            format="json",
        )
        assert invalid_combo_res.status_code == status.HTTP_400_BAD_REQUEST
        assert "tutor_status" in invalid_combo_res.json()["errors"]


# ---------------------------------------------------------------------------
# 5. System Admin User Detail, Guardrails & Transitions (/api/admin/users/{id}/)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestAdminUserDetailAndUpdate:
    def test_admin_user_detail_get_and_404_and_method_not_allowed(self, django_assert_num_queries):
        admin = _make_user("detail_admin@mmu.edu.my", base_role=User.BaseRole.ADMIN)
        target, _ = _make_approved_tutor("detail_target@mmu.edu.my", full_name="Target Tutor")
        client = APIClient()
        client.force_authenticate(user=admin)

        with django_assert_num_queries(1):
            res = client.get(f"/api/admin/users/{target.pk}/")
        assert res.status_code == status.HTTP_200_OK
        assert res.json()["email"] == target.email
        assert res.json()["tutor_profile"]["max_weekly_hours"] == 8

        assert client.get("/api/admin/users/999999/").status_code == status.HTTP_404_NOT_FOUND
        assert (
            client.patch("/api/admin/users/999999/", {"full_name": "Missing"}, format="json")
            .status_code
            == status.HTTP_404_NOT_FOUND
        )
        assert (
            client.delete(f"/api/admin/users/{target.pk}/").status_code
            == status.HTTP_405_METHOD_NOT_ALLOWED
        )

    def test_admin_promote_to_approved_auto_provisions_tutor_profile_and_preserves_existing(self):
        admin = _make_user("promo_admin@mmu.edu.my", base_role=User.BaseRole.ADMIN)
        plain_student = _make_user("plain_student@mmu.edu.my", full_name="Plain Student")
        pending_applicant = _make_user(
            "pending_applicant@mmu.edu.my",
            full_name="Pending Applicant",
            tutor_status=User.TutorStatus.PENDING,
        )
        TutorProfile.objects.create(
            user=pending_applicant,
            bio="Applied bio",
            statement="Applied statement",
            max_weekly_hours=12,
        )

        client = APIClient()
        client.force_authenticate(user=admin)

        # Promote plain student with no TutorProfile -> auto-creates default (max_weekly_hours=4)
        res1 = client.patch(
            f"/api/admin/users/{plain_student.pk}/",
            {"tutor_status": User.TutorStatus.APPROVED},
            format="json",
        )
        assert res1.status_code == status.HTTP_200_OK
        data1 = res1.json()
        assert data1["tutor_status"] == User.TutorStatus.APPROVED
        assert data1["tutor_profile"]["max_weekly_hours"] == 4
        assert data1["tutor_profile"]["approved_by_id"] == admin.pk
        assert data1["tutor_profile"]["approved_at"] is not None

        log1 = AuditLog.objects.filter(entity_name="User", entity_id=str(plain_student.pk)).first()
        assert log1 is not None
        assert log1.action == "ROLE_CHANGED"
        assert log1.metadata["before"]["tutor_status"] == "NONE"
        assert log1.metadata["after"]["tutor_status"] == "APPROVED"
        assert log1.metadata["auto_provisioned_tutor_profile"] is True

        # Promote pending applicant with existing TutorProfile -> preserves max_weekly_hours=12
        res2 = client.patch(
            f"/api/admin/users/{pending_applicant.pk}/",
            {"tutor_status": User.TutorStatus.APPROVED},
            format="json",
        )
        assert res2.status_code == status.HTTP_200_OK
        data2 = res2.json()
        assert data2["tutor_profile"]["max_weekly_hours"] == 12
        assert data2["tutor_profile"]["bio"] == "Applied bio"
        assert data2["tutor_profile"]["approved_by_id"] == admin.pk
        assert data2["tutor_profile"]["approved_at"] is not None

    def test_admin_suspend_tutor_auto_declines_pending_incoming_requests_only(self):
        admin = _make_user("susp_admin@mmu.edu.my", base_role=User.BaseRole.ADMIN)
        tutor_user, tutor_profile = _make_approved_tutor("susp_tutor@mmu.edu.my")
        _, other_tutor = _make_approved_tutor("untouched_tutor@mmu.edu.my")
        student1 = _make_user("susp_s1@mmu.edu.my")
        student2 = _make_user("susp_s2@mmu.edu.my")
        subject = _make_subject(code="CSE6214", title="Software Engineering")
        now = timezone.now()

        # 2 PENDING incoming requests for tutor_profile -> MUST be auto-declined
        pending1 = TutoringRequest.objects.create(
            student=student1,
            tutor=tutor_profile,
            subject=subject,
            learning_need="Pending 1",
            requested_start_at=now + timedelta(days=1),
            requested_end_at=now + timedelta(days=1, hours=1),
            status=TutoringRequest.Status.PENDING,
        )
        pending2 = TutoringRequest.objects.create(
            student=student2,
            tutor=tutor_profile,
            subject=subject,
            learning_need="Pending 2",
            requested_start_at=now + timedelta(days=2),
            requested_end_at=now + timedelta(days=2, hours=1),
            status=TutoringRequest.Status.PENDING,
        )
        # ACCEPTED request for tutor_profile -> MUST NOT be touched
        accepted_req = TutoringRequest.objects.create(
            student=student1,
            tutor=tutor_profile,
            subject=subject,
            learning_need="Already accepted",
            requested_start_at=now + timedelta(days=3),
            requested_end_at=now + timedelta(days=3, hours=1),
            status=TutoringRequest.Status.ACCEPTED,
        )
        # Outgoing PENDING request where tutor_user is the STUDENT -> MUST NOT be touched
        outgoing_req = TutoringRequest.objects.create(
            student=tutor_user,
            tutor=other_tutor,
            subject=subject,
            learning_need="Outgoing as student",
            requested_start_at=now + timedelta(days=4),
            requested_end_at=now + timedelta(days=4, hours=1),
            status=TutoringRequest.Status.PENDING,
        )

        client = APIClient()
        client.force_authenticate(user=admin)
        res = client.patch(
            f"/api/admin/users/{tutor_user.pk}/",
            {"tutor_status": User.TutorStatus.SUSPENDED},
            format="json",
        )
        assert res.status_code == status.HTTP_200_OK
        assert res.json()["tutor_status"] == User.TutorStatus.SUSPENDED

        for req in (pending1, pending2):
            req.refresh_from_db()
            assert req.status == TutoringRequest.Status.DECLINED
            assert req.decision_reason == "Tutor suspended by administrator."

        accepted_req.refresh_from_db()
        outgoing_req.refresh_from_db()
        assert accepted_req.status == TutoringRequest.Status.ACCEPTED
        assert outgoing_req.status == TutoringRequest.Status.PENDING

        log = AuditLog.objects.filter(entity_name="User", entity_id=str(tutor_user.pk)).first()
        assert log is not None
        assert log.action == "TUTOR_SUSPENDED"
        assert log.metadata["before"]["tutor_status"] == "APPROVED"
        assert log.metadata["after"]["tutor_status"] == "SUSPENDED"
        assert log.metadata["auto_declined_pending_requests"] == 2

    def test_admin_role_invariants_deactivate_reactivate_update_and_guardrails(self):
        admin1 = _make_user("guard_admin1@mmu.edu.my", base_role=User.BaseRole.ADMIN)
        admin2 = _make_user("guard_admin2@mmu.edu.my", base_role=User.BaseRole.ADMIN)
        tutor_user, _ = _make_approved_tutor("role_tutor@mmu.edu.my")
        coord = _make_user("role_coord@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)

        client = APIClient()
        client.force_authenticate(user=admin1)

        # 1. Self-deactivation blocked even when another active admin exists
        self_deact = client.patch(
            f"/api/admin/users/{admin1.pk}/",
            {"is_active": False},
            format="json",
        )
        assert self_deact.status_code == status.HTTP_400_BAD_REQUEST
        assert self_deact.json()["code"] == "SELF_DEACTIVATION_FORBIDDEN"

        # 2. Self-demotion blocked even when another active admin exists
        self_demote = client.patch(
            f"/api/admin/users/{admin1.pk}/",
            {"base_role": User.BaseRole.COORDINATOR},
            format="json",
        )
        assert self_demote.status_code == status.HTTP_400_BAD_REQUEST
        assert self_demote.json()["code"] == "SELF_DEMOTION_FORBIDDEN"

        # 3. Explicitly setting non-STUDENT + non-NONE tutor_status blocked
        bad_role_combo = client.patch(
            f"/api/admin/users/{tutor_user.pk}/",
            {"base_role": User.BaseRole.COORDINATOR, "tutor_status": User.TutorStatus.APPROVED},
            format="json",
        )
        assert bad_role_combo.status_code == status.HTTP_400_BAD_REQUEST
        assert bad_role_combo.json()["code"] == "INVALID_ROLE_TUTOR_STATUS"

        # 4. Giving non-NONE tutor_status to an existing COORDINATOR blocked
        bad_coord_tutor = client.patch(
            f"/api/admin/users/{coord.pk}/",
            {"tutor_status": User.TutorStatus.APPROVED},
            format="json",
        )
        assert bad_coord_tutor.status_code == status.HTTP_400_BAD_REQUEST
        assert bad_coord_tutor.json()["code"] == "INVALID_ROLE_TUTOR_STATUS"

        # 5. Changing base_role away from STUDENT (without specifying tutor_status) resets to NONE
        promote_coord = client.patch(
            f"/api/admin/users/{tutor_user.pk}/",
            {"base_role": User.BaseRole.COORDINATOR},
            format="json",
        )
        assert promote_coord.status_code == status.HTTP_200_OK
        assert promote_coord.json()["base_role"] == User.BaseRole.COORDINATOR
        assert promote_coord.json()["tutor_status"] == User.TutorStatus.NONE

        # 6. Full name update logs USER_UPDATED
        rename_res = client.patch(
            f"/api/admin/users/{coord.pk}/",
            {"full_name": "Prof. Updated Coordinator"},
            format="json",
        )
        assert rename_res.status_code == status.HTTP_200_OK
        assert rename_res.json()["full_name"] == "Prof. Updated Coordinator"
        rename_log = AuditLog.objects.filter(entity_name="User", entity_id=str(coord.pk)).first()
        assert rename_log is not None and rename_log.action == "USER_UPDATED"

        # 7. Deactivate & reactivate another admin (succeeds because admin1 remains active)
        deact_res = client.patch(
            f"/api/admin/users/{admin2.pk}/",
            {"is_active": False},
            format="json",
        )
        assert deact_res.status_code == status.HTTP_200_OK
        assert deact_res.json()["is_active"] is False
        deact_log = AuditLog.objects.filter(entity_name="User", entity_id=str(admin2.pk)).first()
        assert deact_log is not None and deact_log.action == "USER_DEACTIVATED"

        # 8. Last active admin check (now only admin1 is active; service rejects demote/deactivate)
        with pytest.raises(DomainValidationError) as exc_demote:
            admin_update_user(actor=coord, user_id=admin1.pk, base_role=User.BaseRole.STUDENT)
        assert exc_demote.value.get_codes() == "LAST_ACTIVE_ADMIN_FORBIDDEN"

        with pytest.raises(DomainValidationError) as exc_deact:
            admin_update_user(actor=coord, user_id=admin1.pk, is_active=False)
        assert exc_deact.value.get_codes() == "LAST_ACTIVE_ADMIN_FORBIDDEN"

        # 9. Reactivate admin2 -> logs USER_REACTIVATED
        react_res = client.patch(
            f"/api/admin/users/{admin2.pk}/",
            {"is_active": True},
            format="json",
        )
        assert react_res.status_code == status.HTTP_200_OK
        assert react_res.json()["is_active"] is True
        react_log = AuditLog.objects.filter(entity_name="User", entity_id=str(admin2.pk)).first()
        assert react_log is not None and react_log.action == "USER_REACTIVATED"

    def test_admin_update_rolls_back_atomically_if_audit_log_fails(self):
        admin = _make_user("atomic_admin@mmu.edu.my", base_role=User.BaseRole.ADMIN)
        tutor_user, tutor_profile = _make_approved_tutor("atomic_tutor@mmu.edu.my")
        student = _make_user("atomic_student@mmu.edu.my")
        subject = _make_subject(code="MAT2013", title="Discrete Math")
        now = timezone.now()
        pending_req = TutoringRequest.objects.create(
            student=student,
            tutor=tutor_profile,
            subject=subject,
            learning_need="Must stay pending on rollback",
            requested_start_at=now + timedelta(days=2),
            requested_end_at=now + timedelta(days=2, hours=1),
            status=TutoringRequest.Status.PENDING,
        )

        with (
            patch(
                "apps.accounts.services.record_audit_log",
                side_effect=RuntimeError("audit boom"),
            ),
            pytest.raises(RuntimeError, match="audit boom"),
        ):
            admin_update_user(
                actor=admin,
                user_id=tutor_user.pk,
                tutor_status=User.TutorStatus.SUSPENDED,
            )

        tutor_user.refresh_from_db()
        pending_req.refresh_from_db()
        assert tutor_user.tutor_status == User.TutorStatus.APPROVED
        assert pending_req.status == TutoringRequest.Status.PENDING


# ---------------------------------------------------------------------------
# 6. Read-Only Audit Logs Feed (/api/admin/audit-logs/)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestAdminAuditLogs:
    def test_audit_logs_read_only_paginated_filtered_searched_and_no_n_plus_one(
        self, django_assert_num_queries
    ):
        admin = _make_user("audit_admin@mmu.edu.my", base_role=User.BaseRole.ADMIN)
        coord = _make_user("audit_coord@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)

        log_old = record_audit_log(
            user=coord,
            action="SUBJECT_CREATED",
            entity_name="Subject",
            entity_id="CSC2104",
            summary="Created subject Data Structures",
            metadata={"code": "CSC2104"},
        )
        log_mid = record_audit_log(
            user=admin,
            action="ROLE_CHANGED",
            entity_name="User",
            entity_id="42",
            summary="Promoted student to approved tutor",
            metadata={"before": {"tutor_status": "NONE"}, "after": {"tutor_status": "APPROVED"}},
        )
        log_new = record_audit_log(
            user=None,
            action="SYSTEM_SEEDED",
            entity_name="System",
            entity_id="demo-99",
            summary="System initialization event",
            metadata={},
        )

        # Backdate log_old and log_mid via raw SQL to test date range filtering deterministically
        # (AuditLogQuerySet intentionally blocks ORM .update()!)
        from django.db import connection

        now = timezone.now()
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE audit_log SET created_at = %s WHERE id = %s",
                [now - timedelta(days=10), log_old.pk],
            )
            cursor.execute(
                "UPDATE audit_log SET created_at = %s WHERE id = %s",
                [now - timedelta(days=3), log_mid.pk],
            )
            cursor.execute(
                "UPDATE audit_log SET created_at = %s WHERE id = %s",
                [now, log_new.pk],
            )

        client = APIClient()
        client.force_authenticate(user=admin)

        # Read-only: POST/PATCH/DELETE rejected with 405
        assert client.post("/api/admin/audit-logs/", {}, format="json").status_code == (
            status.HTTP_405_METHOD_NOT_ALLOWED
        )
        assert client.delete("/api/admin/audit-logs/").status_code == (
            status.HTTP_405_METHOD_NOT_ALLOWED
        )

        # Default feed ordered -created_at with constant 2 queries (COUNT + select_related)
        with django_assert_num_queries(2):
            feed_res = client.get("/api/admin/audit-logs/?page_size=2")
        assert feed_res.status_code == status.HTTP_200_OK
        feed_data = feed_res.json()
        assert feed_data["count"] == 3
        assert [row["id"] for row in feed_data["results"]] == [log_new.pk, log_mid.pk]
        assert feed_data["results"][0]["user"] is None
        assert feed_data["results"][1]["user"]["email"] == admin.email

        # Filter by action (case-insensitive), entity_name, user_id
        action_res = client.get("/api/admin/audit-logs/?action=role_changed")
        assert [row["id"] for row in action_res.json()["results"]] == [log_mid.pk]

        entity_res = client.get("/api/admin/audit-logs/?entity_name=subject")
        assert [row["id"] for row in entity_res.json()["results"]] == [log_old.pk]

        user_res = client.get(f"/api/admin/audit-logs/?user_id={coord.pk}")
        assert [row["id"] for row in user_res.json()["results"]] == [log_old.pk]

        # Search by summary, entity_id, user__email
        assert [
            row["id"]
            for row in client.get("/api/admin/audit-logs/?search=Data Structures").json()["results"]
        ] == [log_old.pk]
        assert [
            row["id"]
            for row in client.get("/api/admin/audit-logs/?search=demo-99").json()["results"]
        ] == [log_new.pk]
        assert [
            row["id"]
            for row in client.get("/api/admin/audit-logs/?search=audit_admin@mmu.edu.my").json()[
                "results"
            ]
        ] == [log_mid.pk]

        # Date range filtering (inclusive YYYY-MM-DD)
        local_today = timezone.localdate()
        d_from = (local_today - timedelta(days=5)).isoformat()
        d_to = (local_today - timedelta(days=1)).isoformat()
        range_res = client.get(f"/api/admin/audit-logs/?date_from={d_from}&date_to={d_to}")
        assert range_res.status_code == status.HTTP_200_OK
        assert [row["id"] for row in range_res.json()["results"]] == [log_mid.pk]

        # Same-day range includes today's log
        today_str = local_today.isoformat()
        same_day_res = client.get(
            f"/api/admin/audit-logs/?date_from={today_str}&date_to={today_str}"
        )
        assert same_day_res.status_code == status.HTTP_200_OK
        assert [row["id"] for row in same_day_res.json()["results"]] == [log_new.pk]

        # date_from > date_to -> 400 (YYYY-MM-DD)
        inverted_res = client.get(f"/api/admin/audit-logs/?date_from={d_to}&date_to={d_from}")
        assert inverted_res.status_code == status.HTTP_400_BAD_REQUEST
        assert inverted_res.json()["code"] == "VALIDATION_ERROR"

        # date_from > date_to -> 400 (ISO datetime)
        dt_from = (now + timedelta(hours=1)).isoformat()
        dt_to = (now - timedelta(hours=1)).isoformat()
        inverted_dt_res = client.get(
            "/api/admin/audit-logs/",
            {"date_from": dt_from, "date_to": dt_to},
        )
        assert inverted_dt_res.status_code == status.HTTP_400_BAD_REQUEST

        # Malformed date or non-integer user_id -> 400
        bad_date_res = client.get("/api/admin/audit-logs/?date_from=not-a-date")
        assert bad_date_res.status_code == status.HTTP_400_BAD_REQUEST
        bad_uid_res = client.get("/api/admin/audit-logs/?user_id=1.5")
        assert bad_uid_res.status_code == status.HTTP_400_BAD_REQUEST


# ---------------------------------------------------------------------------
# 7. OpenAPI 3.1 Schema Verification for Accounts Module Endpoints
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestAccountsOpenApiPaths:
    @override_settings(DEBUG=True)
    def test_accounts_and_admin_paths_exposed_in_openapi_schema(self):
        client = APIClient()
        res = client.get("/api/schema/")
        assert res.status_code == status.HTTP_200_OK
        schema = yaml.safe_load(res.content)
        paths = schema["paths"]

        assert set(paths["/api/profile/"].keys()) == {"get", "patch"}
        assert set(paths["/api/admin/users/"].keys()) == {"get", "post"}
        assert set(paths["/api/admin/users/{id}/"].keys()) == {"get", "patch"}
        assert set(paths["/api/admin/audit-logs/"].keys()) == {"get"}

