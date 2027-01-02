"""Comprehensive integration tests for the catalog & tutor onboarding module."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from decimal import Decimal
from threading import Barrier
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.db import DatabaseError, connections
from rest_framework import status
from rest_framework.test import APIClient

from apps.accounts.models import AcademicProfile, AuditLog, User
from apps.catalog.models import Subject, Topic, TutorProfile, TutorSubjectOffering
from apps.catalog.services import review_offering, review_tutor
from apps.common.exceptions import ConflictError
from apps.diagnostics.models import DiagnosticQuiz, QuizQuestion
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


def _attach_academic_profile(
    user: User,
    *,
    student_id_no: str,
    program: str = "B.Sc. Computer Science",
    year_of_study: int = 3,
    cgpa: Decimal = Decimal("3.75"),
) -> AcademicProfile:
    return AcademicProfile.objects.create(
        user=user,
        student_id_no=student_id_no,
        program=program,
        year_of_study=year_of_study,
        cgpa=cgpa,
    )


def _make_approved_tutor(
    email: str,
    *,
    full_name: str = "Approved Tutor",
    student_id_no: str | None = None,
    max_weekly_hours: int = 10,
) -> tuple[User, TutorProfile]:
    user = _make_user(
        email,
        full_name=full_name,
        base_role=User.BaseRole.STUDENT,
        tutor_status=User.TutorStatus.APPROVED,
    )
    if student_id_no:
        _attach_academic_profile(user, student_id_no=student_id_no)
    profile = TutorProfile.objects.create(
        user=user,
        bio="Experienced peer tutor",
        statement="Happy to support peers",
        max_weekly_hours=max_weekly_hours,
    )
    return user, profile


def _client_for(user: User | None) -> APIClient:
    client = APIClient()
    if user is not None:
        client.force_authenticate(user=user)
    return client


# ---------------------------------------------------------------------------
# 1. Subject & Topic Catalog CRUD, Filtering, Protected Delete, Audit & N+1
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestCatalogSubjectAndTopicCRUD:
    def test_subject_crud_normalization_uniqueness_and_audit_log(self):
        coord = _make_user("coord_cat@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        student = _make_user("stud_cat@mmu.edu.my")
        coord_client = _client_for(coord)
        student_client = _client_for(student)

        # Create normalizes code to uppercase and strips whitespace
        create_res = coord_client.post(
            "/api/catalog/subjects/",
            {
                "code": "  csc2104  ",
                "title": "  Data Structures and Algorithms  ",
                "department": "  Faculty of Computing and Informatics  ",
            },
            format="json",
        )
        assert create_res.status_code == status.HTTP_201_CREATED
        subj_data = create_res.json()
        assert subj_data["code"] == "CSC2104"
        assert subj_data["title"] == "Data Structures and Algorithms"
        assert subj_data["department"] == "Faculty of Computing and Informatics"
        assert subj_data["is_active"] is True
        assert subj_data["topics"] == []

        # AuditLog recorded for SUBJECT_CREATED
        created_log = AuditLog.objects.get(
            action="SUBJECT_CREATED",
            entity_name="Subject",
            entity_id=str(subj_data["id"]),
        )
        assert created_log.user_id == coord.pk
        assert created_log.metadata["before"] is None
        assert created_log.metadata["after"]["code"] == "CSC2104"

        # Case-insensitive duplicate code rejected with clean 400
        dup_res = coord_client.post(
            "/api/catalog/subjects/",
            {
                "code": "CsC2104",
                "title": "Duplicate",
                "department": "FCI",
            },
            format="json",
        )
        assert dup_res.status_code == status.HTTP_400_BAD_REQUEST
        assert dup_res.json()["code"] == "VALIDATION_ERROR"
        assert "code" in dup_res.json()["errors"]

        # Create second subject for filtering/search/patch conflict testing
        s2_res = coord_client.post(
            "/api/catalog/subjects/",
            {
                "code": "mat2013",
                "title": "Discrete Mathematics",
                "department": "Faculty of Engineering",
                "is_active": False,
            },
            format="json",
        )
        assert s2_res.status_code == status.HTTP_201_CREATED
        s2_id = s2_res.json()["id"]

        # Student can list, filter, search, and retrieve subjects
        list_res = student_client.get("/api/catalog/subjects/")
        assert list_res.status_code == status.HTTP_200_OK
        assert list_res.json()["count"] == 2

        dept_res = student_client.get(
            "/api/catalog/subjects/",
            {"department": "faculty of engineering"},
        )
        assert dept_res.status_code == status.HTTP_200_OK
        assert [s["code"] for s in dept_res.json()["results"]] == ["MAT2013"]

        active_res = student_client.get("/api/catalog/subjects/", {"is_active": "true"})
        assert active_res.status_code == status.HTTP_200_OK
        assert [s["code"] for s in active_res.json()["results"]] == ["CSC2104"]

        search_res = student_client.get("/api/catalog/subjects/", {"search": "discrete"})
        assert search_res.status_code == status.HTTP_200_OK
        assert [s["code"] for s in search_res.json()["results"]] == ["MAT2013"]

        detail_res = student_client.get(f"/api/catalog/subjects/{subj_data['id']}/")
        assert detail_res.status_code == status.HTTP_200_OK
        assert detail_res.json()["code"] == "CSC2104"

        # PATCH conflict with another subject's code -> clean 400
        patch_conflict = coord_client.patch(
            f"/api/catalog/subjects/{s2_id}/",
            {"code": "csc2104"},
            format="json",
        )
        assert patch_conflict.status_code == status.HTTP_400_BAD_REQUEST
        assert patch_conflict.json()["code"] == "VALIDATION_ERROR"

        # PATCH valid update records before/after in AuditLog
        patch_res = coord_client.patch(
            f"/api/catalog/subjects/{s2_id}/",
            {"code": "mat2014", "title": "Applied Discrete Math", "is_active": True},
            format="json",
        )
        assert patch_res.status_code == status.HTTP_200_OK
        assert patch_res.json()["code"] == "MAT2014"
        assert patch_res.json()["is_active"] is True

        updated_log = AuditLog.objects.get(
            action="SUBJECT_UPDATED",
            entity_name="Subject",
            entity_id=str(s2_id),
        )
        assert updated_log.metadata["before"]["code"] == "MAT2013"
        assert updated_log.metadata["before"]["is_active"] is False
        assert updated_log.metadata["after"]["code"] == "MAT2014"
        assert updated_log.metadata["after"]["is_active"] is True

        # DELETE unreferenced subject succeeds and logs SUBJECT_DELETED
        del_res = coord_client.delete(f"/api/catalog/subjects/{s2_id}/")
        assert del_res.status_code == status.HTTP_204_NO_CONTENT
        assert not Subject.objects.filter(pk=s2_id).exists()

        deleted_log = AuditLog.objects.get(
            action="SUBJECT_DELETED",
            entity_name="Subject",
            entity_id=str(s2_id),
        )
        assert deleted_log.metadata["before"]["code"] == "MAT2014"
        assert deleted_log.metadata["after"] is None

    def test_subject_delete_blocked_with_409_listing_all_blockers(self):
        coord = _make_user("coord_blk@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        student = _make_user("stud_blk@mmu.edu.my")
        _, tutor_profile = _make_approved_tutor("tutor_blk@mmu.edu.my")
        subject = Subject.objects.create(code="CDS2214", title="Database Systems", department="FCI")

        # Attach all 4 linked blocker types
        Topic.objects.create(subject=subject, name="Normalization", difficulty="MEDIUM")
        TutorSubjectOffering.objects.create(
            tutor=tutor_profile,
            subject=subject,
            achieved_grade="A",
            approval_status=TutorSubjectOffering.ApprovalStatus.APPROVED,
        )
        DiagnosticQuiz.objects.create(
            subject=subject,
            created_by=coord,
            title="DB Readiness",
        )
        TutoringRequest.objects.create(
            student=student,
            subject=subject,
            learning_need="Need SQL help",
        )

        res = _client_for(coord).delete(f"/api/catalog/subjects/{subject.pk}/")
        assert res.status_code == status.HTTP_409_CONFLICT
        body = res.json()
        assert body["code"] == "RESOURCE_IN_USE"
        assert body["errors"]["blockers"] == {
            "topics": 1,
            "tutor_offerings": 1,
            "diagnostic_quizzes": 1,
            "tutoring_requests": 1,
        }
        assert set(body["errors"]["referenced_by"]) == {
            "topic",
            "tutorsubjectoffering",
            "diagnosticquiz",
            "tutoringrequest",
        }
        assert Subject.objects.filter(pk=subject.pk).exists()
        assert not AuditLog.objects.filter(
            action="SUBJECT_DELETED",
            entity_id=str(subject.pk),
        ).exists()

    def test_topic_crud_uniqueness_protected_delete_and_audit_log(self):
        coord = _make_user("coord_top@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        student = _make_user("stud_top@mmu.edu.my")
        subject = Subject.objects.create(code="CSE6214", title="SE Fundamentals", department="FCI")

        coord_client = _client_for(coord)
        student_client = _client_for(student)

        # Create topic
        create_res = coord_client.post(
            f"/api/catalog/subjects/{subject.pk}/topics/",
            {"name": "  Requirements Engineering  ", "difficulty": "EASY"},
            format="json",
        )
        assert create_res.status_code == status.HTTP_201_CREATED
        topic_data = create_res.json()
        assert topic_data["name"] == "Requirements Engineering"
        assert topic_data["difficulty"] == "EASY"
        assert topic_data["subject_id"] == subject.pk

        assert AuditLog.objects.filter(
            action="TOPIC_CREATED",
            entity_name="Topic",
            entity_id=str(topic_data["id"]),
        ).exists()

        # Duplicate (subject, name) rejected cleanly (case-insensitive)
        dup_res = coord_client.post(
            f"/api/catalog/subjects/{subject.pk}/topics/",
            {"name": "requirements engineering", "difficulty": "HARD"},
            format="json",
        )
        assert dup_res.status_code == status.HTTP_400_BAD_REQUEST
        assert dup_res.json()["code"] == "VALIDATION_ERROR"

        # Invalid difficulty rejected cleanly
        bad_diff = coord_client.post(
            f"/api/catalog/subjects/{subject.pk}/topics/",
            {"name": "Testing", "difficulty": "IMPOSSIBLE"},
            format="json",
        )
        assert bad_diff.status_code == status.HTTP_400_BAD_REQUEST

        # Student can list topics for the subject
        list_res = student_client.get(f"/api/catalog/subjects/{subject.pk}/topics/")
        assert list_res.status_code == status.HTTP_200_OK
        assert list_res.json()["count"] == 1

        # Update topic records before/after audit log
        patch_res = coord_client.patch(
            f"/api/catalog/topics/{topic_data['id']}/",
            {"name": "Requirements & Use Cases", "difficulty": "MEDIUM"},
            format="json",
        )
        assert patch_res.status_code == status.HTTP_200_OK
        assert patch_res.json()["difficulty"] == "MEDIUM"

        upd_log = AuditLog.objects.get(
            action="TOPIC_UPDATED",
            entity_name="Topic",
            entity_id=str(topic_data["id"]),
        )
        assert upd_log.metadata["before"]["name"] == "Requirements Engineering"
        assert upd_log.metadata["before"]["difficulty"] == "EASY"
        assert upd_log.metadata["after"]["name"] == "Requirements & Use Cases"
        assert upd_log.metadata["after"]["difficulty"] == "MEDIUM"

        # Attach a QuizQuestion -> DELETE returns 409 RESOURCE_IN_USE listing blockers
        quiz = DiagnosticQuiz.objects.create(subject=subject, created_by=coord, title="SE Quiz")
        question = QuizQuestion.objects.create(
            quiz=quiz,
            topic_id=topic_data["id"],
            difficulty="MEDIUM",
            position=1,
            question_text="What is a use case?",
        )

        blocked_del = coord_client.delete(f"/api/catalog/topics/{topic_data['id']}/")
        assert blocked_del.status_code == status.HTTP_409_CONFLICT
        assert blocked_del.json()["code"] == "RESOURCE_IN_USE"
        assert blocked_del.json()["errors"]["blockers"] == {"quiz_questions": 1}
        assert Topic.objects.filter(pk=topic_data["id"]).exists()

        # Once unreferenced, delete succeeds and records TOPIC_DELETED
        question.delete()
        del_res = coord_client.delete(f"/api/catalog/topics/{topic_data['id']}/")
        assert del_res.status_code == status.HTTP_204_NO_CONTENT
        assert not Topic.objects.filter(pk=topic_data["id"]).exists()

        del_log = AuditLog.objects.get(
            action="TOPIC_DELETED",
            entity_name="Topic",
            entity_id=str(topic_data["id"]),
        )
        assert del_log.metadata["before"]["name"] == "Requirements & Use Cases"
        assert del_log.metadata["after"] is None

    def test_catalog_write_rolls_back_atomically_when_audit_log_fails(self):
        coord = _make_user("coord_roll@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        with (
            patch(
                "apps.catalog.services.record_audit_log",
                side_effect=DatabaseError("audit write failed"),
            ),
            pytest.raises(DatabaseError),
        ):
            _client_for(coord).post(
                "/api/catalog/subjects/",
                {"code": "ROL1001", "title": "Rollback Test", "department": "FCI"},
                format="json",
            )
        assert not Subject.objects.filter(code="ROL1001").exists()

    def test_catalog_rbac_matrix_and_subject_list_num_queries(self, django_assert_num_queries):
        _make_user("coord_rbac@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        admin = _make_user("admin_rbac@mmu.edu.my", base_role=User.BaseRole.ADMIN)
        student = _make_user("stud_rbac@mmu.edu.my")
        tutor, _ = _make_approved_tutor("tutor_rbac@mmu.edu.my")

        subjects = []
        for idx in range(5):
            subj = Subject.objects.create(
                code=f"SUB{100 + idx}",
                title=f"Subject {idx}",
                department="FCI",
            )
            subjects.append(subj)
            for t_idx in range(3):
                Topic.objects.create(subject=subj, name=f"Topic {t_idx}", difficulty="MEDIUM")

        # Anonymous rejected on reads and writes
        anon = _client_for(None)
        assert anon.get("/api/catalog/subjects/").status_code == status.HTTP_403_FORBIDDEN
        assert anon.post("/api/catalog/subjects/", {}, format="json").status_code == (
            status.HTTP_403_FORBIDDEN
        )

        # Non-coordinators can read but cannot write
        for non_coord in (student, tutor, admin):
            c = _client_for(non_coord)
            assert c.get("/api/catalog/subjects/").status_code == status.HTTP_200_OK
            assert (
                c.post(
                    "/api/catalog/subjects/",
                    {"code": "NOPE101", "title": "Blocked", "department": "FCI"},
                    format="json",
                ).status_code
                == status.HTTP_403_FORBIDDEN
            )
            assert (
                c.patch(
                    f"/api/catalog/subjects/{subjects[0].pk}/",
                    {"title": "Nope"},
                    format="json",
                ).status_code
                == status.HTTP_403_FORBIDDEN
            )
            assert (
                c.delete(
                    f"/api/catalog/subjects/{subjects[0].pk}/",
                ).status_code
                == status.HTTP_403_FORBIDDEN
            )
            assert (
                c.post(
                    f"/api/catalog/subjects/{subjects[0].pk}/topics/",
                    {"name": "Blocked Topic", "difficulty": "EASY"},
                    format="json",
                ).status_code
                == status.HTTP_403_FORBIDDEN
            )

        # Constant query count (COUNT + subjects + prefetched topics = 3 queries)
        student_client = _client_for(student)
        with django_assert_num_queries(3):
            res = student_client.get("/api/catalog/subjects/")
        assert res.status_code == status.HTTP_200_OK
        assert res.json()["count"] == 5
        assert all(len(s["topics"]) == 3 for s in res.json()["results"])


# ---------------------------------------------------------------------------
# 2. Tutor Application, Revision Resubmission, Profile & Self-Service Offerings
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestTutorOnboardingAndSelfService:
    def test_apply_requires_academic_profile_valid_offerings_and_handles_revision(self):
        s1 = Subject.objects.create(code="CSC2104", title="DSA", department="FCI", is_active=True)
        s2 = Subject.objects.create(code="CDS2214", title="DB", department="FCI", is_active=True)
        s3 = Subject.objects.create(code="CSE6214", title="SE", department="FCI", is_active=True)
        inactive = Subject.objects.create(
            code="OLD1001", title="Retired", department="FCI", is_active=False
        )

        student = _make_user("applicant@mmu.edu.my", full_name="Applicant One")
        coord = _make_user("coord_app@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        client = _client_for(student)

        # GET /api/tutors/me/ before applying returns NONE + null profile + []
        me_before = client.get("/api/tutors/me/")
        assert me_before.status_code == status.HTTP_200_OK
        assert me_before.json() == {
            "tutor_status": "NONE",
            "tutor_profile": None,
            "offerings": [],
        }

        # Missing AcademicProfile -> 400 ACADEMIC_PROFILE_REQUIRED
        no_profile = client.post(
            "/api/tutors/apply/",
            {
                "bio": "Year 3 student",
                "statement": "Love teaching algorithms",
                "max_weekly_hours": 8,
                "offerings": [{"subject_id": s1.pk, "achieved_grade": "A+"}],
            },
            format="json",
        )
        assert no_profile.status_code == status.HTTP_400_BAD_REQUEST
        assert no_profile.json()["code"] == "ACADEMIC_PROFILE_REQUIRED"

        # Attach AcademicProfile
        _attach_academic_profile(student, student_id_no="1211105001")

        # Validation failures: empty offerings, duplicate subject, inactive subject, invalid hours
        assert (
            client.post(
                "/api/tutors/apply/",
                {
                    "bio": "Bio",
                    "statement": "Stmt",
                    "max_weekly_hours": 8,
                    "offerings": [],
                },
                format="json",
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )
        assert (
            client.post(
                "/api/tutors/apply/",
                {
                    "bio": "Bio",
                    "statement": "Stmt",
                    "max_weekly_hours": 8,
                    "offerings": [
                        {"subject_id": s1.pk, "achieved_grade": "A+"},
                        {"subject_id": s1.pk, "achieved_grade": "A"},
                    ],
                },
                format="json",
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )
        assert (
            client.post(
                "/api/tutors/apply/",
                {
                    "bio": "Bio",
                    "statement": "Stmt",
                    "max_weekly_hours": 8,
                    "offerings": [{"subject_id": inactive.pk, "achieved_grade": "A"}],
                },
                format="json",
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )
        assert (
            client.post(
                "/api/tutors/apply/",
                {
                    "bio": "Bio",
                    "statement": "Stmt",
                    "max_weekly_hours": 21,
                    "offerings": [{"subject_id": s1.pk, "achieved_grade": "A"}],
                },
                format="json",
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )

        # Valid initial application -> 201, tutor_status=PENDING, offerings=PENDING
        apply_res = client.post(
            "/api/tutors/apply/",
            {
                "bio": "Year 3 CS student",
                "statement": "Enjoy mentoring peers",
                "max_weekly_hours": 10,
                "offerings": [
                    {"subject_id": s1.pk, "achieved_grade": "A+"},
                    {"subject_id": s2.pk, "achieved_grade": "B+"},
                ],
            },
            format="json",
        )
        assert apply_res.status_code == status.HTTP_201_CREATED
        data = apply_res.json()
        assert data["tutor_status"] == "PENDING"
        assert data["tutor_profile"]["max_weekly_hours"] == 10
        assert len(data["offerings"]) == 2
        assert all(o["approval_status"] == "PENDING" for o in data["offerings"])

        # Duplicate pending application rejected with 409
        dup_pending = client.post(
            "/api/tutors/apply/",
            {
                "bio": "Updated",
                "statement": "Updated",
                "max_weekly_hours": 5,
                "offerings": [{"subject_id": s1.pk, "achieved_grade": "A+"}],
            },
            format="json",
        )
        assert dup_pending.status_code == status.HTTP_409_CONFLICT
        assert dup_pending.json()["code"] == "TUTOR_APPLICATION_ALREADY_PENDING"

        # Coordinator rejects application -> student status REJECTED, offerings REJECTED
        rej_res = _client_for(coord).patch(
            f"/api/coordinator/tutors/{student.pk}/review/",
            {"action": "REJECT", "reason": "Please provide a stronger tutoring statement."},
            format="json",
        )
        assert rej_res.status_code == status.HTTP_200_OK
        assert rej_res.json()["tutor_status"] == "REJECTED"

        # Revision resubmission from REJECTED succeeds and updates offerings cleanly
        student.refresh_from_db()
        resubmit_res = _client_for(student).post(
            "/api/tutors/apply/",
            {
                "bio": "Revised bio with lab tutor experience",
                "statement": "Detailed plan for structured weekly problem-solving drills.",
                "max_weekly_hours": 12,
                "offerings": [
                    {"subject_id": s1.pk, "achieved_grade": "A+"},
                    {"subject_id": s3.pk, "achieved_grade": "A"},
                ],
            },
            format="json",
        )
        assert resubmit_res.status_code == status.HTTP_201_CREATED
        resub_data = resubmit_res.json()
        assert resub_data["tutor_status"] == "PENDING"
        assert resub_data["tutor_profile"]["max_weekly_hours"] == 12
        assert resub_data["tutor_profile"]["review_reason"] == ""
        assert [o["subject_code"] for o in resub_data["offerings"]] == ["CSC2104", "CSE6214"]
        assert all(o["approval_status"] == "PENDING" for o in resub_data["offerings"])
        # Old unsubmitted rejected subject (CDS2214) was cleaned up
        assert not TutorSubjectOffering.objects.filter(tutor_id=student.pk, subject=s2).exists()

    def test_apply_rejected_for_approved_and_suspended_tutors_and_non_students(self):
        subj = Subject.objects.create(code="MAT2013", title="Discrete Math", department="FCI")
        approved_user, _ = _make_approved_tutor(
            "already_app@mmu.edu.my", student_id_no="1211105010"
        )
        suspended_user, _ = _make_approved_tutor(
            "already_susp@mmu.edu.my", student_id_no="1211105011"
        )
        suspended_user.tutor_status = User.TutorStatus.SUSPENDED
        suspended_user.save(update_fields=["tutor_status"])
        coord = _make_user("coord_noapply@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)

        payload = {
            "bio": "Bio",
            "statement": "Stmt",
            "max_weekly_hours": 5,
            "offerings": [{"subject_id": subj.pk, "achieved_grade": "A"}],
        }

        res_app = _client_for(approved_user).post("/api/tutors/apply/", payload, format="json")
        assert res_app.status_code == status.HTTP_409_CONFLICT
        assert res_app.json()["code"] == "ALREADY_APPROVED_TUTOR"

        res_susp = _client_for(suspended_user).post("/api/tutors/apply/", payload, format="json")
        assert res_susp.status_code == status.HTTP_409_CONFLICT
        assert res_susp.json()["code"] == "TUTOR_ACCOUNT_SUSPENDED"

        res_coord = _client_for(coord).post("/api/tutors/apply/", payload, format="json")
        assert res_coord.status_code == status.HTTP_403_FORBIDDEN

    def test_tutor_me_patch_and_offerings_crud_with_scheduled_session_protection(
        self, django_assert_num_queries
    ):
        s1 = Subject.objects.create(code="CSC2104", title="DSA", department="FCI")
        s2 = Subject.objects.create(code="CDS2214", title="DB", department="FCI")
        s3 = Subject.objects.create(code="CSE6214", title="SE", department="FCI")
        inactive = Subject.objects.create(
            code="RET1000", title="Retired", department="FCI", is_active=False
        )

        tutor_user, tutor_profile = _make_approved_tutor(
            "me_tutor@mmu.edu.my", student_id_no="1211105020"
        )
        other_tutor, other_profile = _make_approved_tutor(
            "other_tutor@mmu.edu.my", student_id_no="1211105021"
        )
        student = _make_user("me_student@mmu.edu.my")

        o1 = TutorSubjectOffering.objects.create(
            tutor=tutor_profile,
            subject=s1,
            achieved_grade="A+",
            approval_status=TutorSubjectOffering.ApprovalStatus.APPROVED,
        )
        other_offering = TutorSubjectOffering.objects.create(
            tutor=other_profile,
            subject=s1,
            achieved_grade="A",
            approval_status=TutorSubjectOffering.ApprovalStatus.APPROVED,
        )

        tutor_client = _client_for(tutor_user)

        # Plain student cannot PATCH /api/tutors/me/ or access /api/tutors/me/offerings/
        student_client = _client_for(student)
        assert (
            student_client.patch(
                "/api/tutors/me/", {"max_weekly_hours": 5}, format="json"
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert student_client.get("/api/tutors/me/offerings/").status_code == (
            status.HTTP_403_FORBIDDEN
        )

        # Approved tutor PATCH /api/tutors/me/
        patch_res = tutor_client.patch(
            "/api/tutors/me/",
            {
                "bio": "Updated specialized bio",
                "statement": "Updated teaching statement",
                "max_weekly_hours": 15,
            },
            format="json",
        )
        assert patch_res.status_code == status.HTTP_200_OK
        assert patch_res.json()["tutor_profile"]["bio"] == "Updated specialized bio"
        assert patch_res.json()["tutor_profile"]["max_weekly_hours"] == 15

        # Invalid max_weekly_hours rejected
        assert (
            tutor_client.patch(
                "/api/tutors/me/", {"max_weekly_hours": 0}, format="json"
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )

        # POST /api/tutors/me/offerings/ adds PENDING offering
        add_res = tutor_client.post(
            "/api/tutors/me/offerings/",
            {"subject_id": s2.pk, "achieved_grade": "A"},
            format="json",
        )
        assert add_res.status_code == status.HTTP_201_CREATED
        o2_id = add_res.json()["id"]
        assert add_res.json()["approval_status"] == "PENDING"
        assert add_res.json()["subject_code"] == "CDS2214"

        # Duplicate offering rejected -> 409
        dup_res = tutor_client.post(
            "/api/tutors/me/offerings/",
            {"subject_id": s2.pk, "achieved_grade": "A+"},
            format="json",
        )
        assert dup_res.status_code == status.HTTP_409_CONFLICT
        assert dup_res.json()["code"] == "OFFERING_ALREADY_EXISTS"

        # Inactive subject rejected -> 400
        inact_res = tutor_client.post(
            "/api/tutors/me/offerings/",
            {"subject_id": inactive.pk, "achieved_grade": "A"},
            format="json",
        )
        assert inact_res.status_code == status.HTTP_400_BAD_REQUEST

        # Add a third offering to verify GET /api/tutors/me/ and /offerings/ constant queries
        TutorSubjectOffering.objects.create(
            tutor=tutor_profile,
            subject=s3,
            achieved_grade="A-",
            approval_status=TutorSubjectOffering.ApprovalStatus.PENDING,
        )
        with django_assert_num_queries(2):
            me_res = tutor_client.get("/api/tutors/me/")
        assert me_res.status_code == status.HTTP_200_OK
        assert len(me_res.json()["offerings"]) == 3

        with django_assert_num_queries(2):
            list_res = tutor_client.get("/api/tutors/me/offerings/")
        assert list_res.status_code == status.HTTP_200_OK
        assert list_res.json()["count"] == 3

        # Cannot delete another tutor's offering -> 404
        assert (
            tutor_client.delete(f"/api/tutors/me/offerings/{other_offering.pk}/").status_code
            == status.HTTP_404_NOT_FOUND
        )

        # Create active SCHEDULED session on s1 -> DELETE o1 blocked with 409
        start = datetime(2027, 4, 10, 14, 0, tzinfo=KL_TZ)
        req = TutoringRequest.objects.create(
            student=student,
            tutor=tutor_profile,
            subject=s1,
            learning_need="Need BST help",
            requested_start_at=start,
            requested_end_at=start + timedelta(hours=1),
            status=TutoringRequest.Status.ACCEPTED,
        )
        session = TutoringSession.objects.create(
            request=req,
            student=student,
            tutor=tutor_profile,
            start_at=start,
            end_at=start + timedelta(hours=1),
            status=TutoringSession.Status.SCHEDULED,
        )

        blocked = tutor_client.delete(f"/api/tutors/me/offerings/{o1.pk}/")
        assert blocked.status_code == status.HTTP_409_CONFLICT
        assert blocked.json()["code"] == "RESOURCE_IN_USE"
        assert blocked.json()["errors"]["blockers"] == {"scheduled_sessions": 1}

        # Deleting offering without active scheduled sessions succeeds
        assert (
            tutor_client.delete(f"/api/tutors/me/offerings/{o2_id}/").status_code
            == status.HTTP_204_NO_CONTENT
        )
        assert not TutorSubjectOffering.objects.filter(pk=o2_id).exists()

        # Once session is COMPLETED, deleting o1 succeeds
        session.status = TutoringSession.Status.COMPLETED
        session.save(update_fields=["status"])
        assert (
            tutor_client.delete(f"/api/tutors/me/offerings/{o1.pk}/").status_code
            == status.HTTP_204_NO_CONTENT
        )
        assert other_tutor.pk is not None


# ---------------------------------------------------------------------------
# 3. Coordinator Tutor Directory, Review Lifecycle & Offering Reviews
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestCoordinatorTutorAndOfferingReviews:
    def test_coordinator_tutor_directory_filters_search_rbac_and_num_queries(
        self, django_assert_num_queries
    ):
        coord = _make_user("coord_dir@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        student_plain = _make_user("plain_dir@mmu.edu.my")
        _attach_academic_profile(student_plain, student_id_no="1221109999")
        admin = _make_user("admin_dir@mmu.edu.my", base_role=User.BaseRole.ADMIN)

        s_fci = Subject.objects.create(
            code="CSC2104", title="DSA", department="Faculty of Computing and Informatics"
        )
        s_eng = Subject.objects.create(
            code="ENG1010", title="Circuits", department="Faculty of Engineering"
        )

        # Create 4 tutors/applicants with varied statuses, subjects, departments
        t1, p1 = _make_approved_tutor(
            "aiman.tutor@mmu.edu.my", full_name="Aiman Hakim", student_id_no="1211101111"
        )
        TutorSubjectOffering.objects.create(
            tutor=p1, subject=s_fci, achieved_grade="A+", approval_status="APPROVED"
        )
        TutorSubjectOffering.objects.create(
            tutor=p1, subject=s_eng, achieved_grade="A", approval_status="PENDING"
        )

        t2 = _make_user(
            "siti.applicant@mmu.edu.my",
            full_name="Siti Nurhaliza",
            tutor_status=User.TutorStatus.PENDING,
        )
        _attach_academic_profile(t2, student_id_no="1211102222")
        p2 = TutorProfile.objects.create(user=t2, bio="Pending bio", statement="Pending stmt")
        TutorSubjectOffering.objects.create(
            tutor=p2, subject=s_fci, achieved_grade="A", approval_status="PENDING"
        )

        t3, p3 = _make_approved_tutor(
            "farid.suspended@mmu.edu.my", full_name="Farid Zain", student_id_no="1211103333"
        )
        t3.tutor_status = User.TutorStatus.SUSPENDED
        t3.save(update_fields=["tutor_status"])
        TutorSubjectOffering.objects.create(
            tutor=p3, subject=s_eng, achieved_grade="B+", approval_status="APPROVED"
        )

        # RBAC: student, approved tutor, admin blocked with 403
        for forbidden in (student_plain, t1, admin):
            assert _client_for(forbidden).get("/api/coordinator/tutors/").status_code == (
                status.HTTP_403_FORBIDDEN
            )

        coord_client = _client_for(coord)

        # Constant query count: COUNT + Users(select_related academic/tutor) + Prefetch offerings
        with django_assert_num_queries(3):
            all_res = coord_client.get("/api/coordinator/tutors/")
        assert all_res.status_code == status.HTTP_200_OK
        # Plain student with tutor_status=NONE is excluded; only the 3 tutors/applicants appear
        assert all_res.json()["count"] == 3

        # Filter by tutor_status
        pending_res = coord_client.get("/api/coordinator/tutors/", {"tutor_status": "PENDING"})
        assert [u["email"] for u in pending_res.json()["results"]] == ["siti.applicant@mmu.edu.my"]

        # Filter by subject_id (no duplicate rows even with multiple offerings)
        subj_res = coord_client.get("/api/coordinator/tutors/", {"subject_id": s_fci.pk})
        assert {u["email"] for u in subj_res.json()["results"]} == {
            "aiman.tutor@mmu.edu.my",
            "siti.applicant@mmu.edu.my",
        }

        # Filter by department
        dept_res = coord_client.get(
            "/api/coordinator/tutors/", {"department": "faculty of engineering"}
        )
        assert {u["email"] for u in dept_res.json()["results"]} == {
            "aiman.tutor@mmu.edu.my",
            "farid.suspended@mmu.edu.my",
        }

        # Search by full_name, email, and academic_profile__student_id_no
        assert [
            u["email"]
            for u in coord_client.get("/api/coordinator/tutors/", {"search": "1211102222"}).json()[
                "results"
            ]
        ] == ["siti.applicant@mmu.edu.my"]
        assert [
            u["email"]
            for u in coord_client.get("/api/coordinator/tutors/", {"search": "Farid"}).json()[
                "results"
            ]
        ] == ["farid.suspended@mmu.edu.my"]
        assert [
            u["email"]
            for u in coord_client.get(
                "/api/coordinator/tutors/", {"search": "aiman.tutor@"}
            ).json()["results"]
        ] == ["aiman.tutor@mmu.edu.my"]

    def test_coordinator_tutor_approve_with_mixed_offerings_suspend_auto_decline_and_reactivate(
        self,
    ):
        coord = _make_user("coord_rev@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        student = _make_user("requester@mmu.edu.my")
        applicant = _make_user(
            "cand_rev@mmu.edu.my",
            full_name="Candidate Tutor",
            tutor_status=User.TutorStatus.PENDING,
        )
        _attach_academic_profile(applicant, student_id_no="1211104444")
        profile = TutorProfile.objects.create(
            user=applicant, bio="Bio", statement="Statement", max_weekly_hours=10
        )

        s1 = Subject.objects.create(code="CSC2104", title="DSA", department="FCI")
        s2 = Subject.objects.create(code="CDS2214", title="DB", department="FCI")
        o1 = TutorSubjectOffering.objects.create(
            tutor=profile, subject=s1, achieved_grade="A+", approval_status="PENDING"
        )
        o2 = TutorSubjectOffering.objects.create(
            tutor=profile, subject=s2, achieved_grade="B", approval_status="PENDING"
        )

        coord_client = _client_for(coord)

        # APPROVE without any approved offering -> 400 NO_APPROVED_OFFERINGS
        no_off = coord_client.patch(
            f"/api/coordinator/tutors/{applicant.pk}/review/",
            {"action": "APPROVE"},
            format="json",
        )
        assert no_off.status_code == status.HTTP_400_BAD_REQUEST
        assert no_off.json()["code"] == "NO_APPROVED_OFFERINGS"

        # APPROVE approving o1 and rejecting o2 with reason (UC-15/UC-16)
        approve_res = coord_client.patch(
            f"/api/coordinator/tutors/{applicant.pk}/review/",
            {
                "action": "APPROVE",
                "reason": "Strong DSA grade; DB grade below department threshold.",
                "approved_offering_ids": [o1.pk],
                "rejected_offerings": [
                    {"offering_id": o2.pk, "reason": "Requires at least A- for CDS2214."}
                ],
            },
            format="json",
        )
        assert approve_res.status_code == status.HTTP_200_OK
        app_data = approve_res.json()
        assert app_data["tutor_status"] == "APPROVED"
        assert app_data["tutor_profile"]["approved_by_id"] == coord.pk
        assert app_data["tutor_profile"]["approved_at"] is not None
        offerings_by_id = {o["id"]: o for o in app_data["offerings"]}
        assert offerings_by_id[o1.pk]["approval_status"] == "APPROVED"
        assert offerings_by_id[o2.pk]["approval_status"] == "REJECTED"
        assert offerings_by_id[o2.pk]["review_reason"] == "Requires at least A- for CDS2214."

        assert AuditLog.objects.filter(
            action="TUTOR_APPROVED",
            entity_name="TutorProfile",
            entity_id=str(applicant.pk),
        ).exists()

        # Stale APPROVE on already APPROVED tutor -> 409 INVALID_STATUS_TRANSITION
        stale_app = coord_client.patch(
            f"/api/coordinator/tutors/{applicant.pk}/review/",
            {"action": "APPROVE", "approve_all_pending_offerings": True},
            format="json",
        )
        assert stale_app.status_code == status.HTTP_409_CONFLICT
        assert stale_app.json()["code"] == "INVALID_STATUS_TRANSITION"

        # Create PENDING and ACCEPTED incoming requests for this tutor
        start_1 = datetime(2027, 5, 10, 14, 0, tzinfo=KL_TZ)
        start_2 = datetime(2027, 5, 11, 14, 0, tzinfo=KL_TZ)
        pending_req = TutoringRequest.objects.create(
            student=student,
            tutor=profile,
            subject=s1,
            learning_need="Need help on graphs",
            requested_start_at=start_1,
            requested_end_at=start_1 + timedelta(hours=1),
            status=TutoringRequest.Status.PENDING,
        )
        accepted_req = TutoringRequest.objects.create(
            student=student,
            tutor=profile,
            subject=s1,
            learning_need="Already accepted",
            requested_start_at=start_2,
            requested_end_at=start_2 + timedelta(hours=1),
            status=TutoringRequest.Status.ACCEPTED,
        )

        # SUSPEND requires non-blank reason -> 400 when blank
        assert (
            coord_client.patch(
                f"/api/coordinator/tutors/{applicant.pk}/review/",
                {"action": "SUSPEND", "reason": "   "},
                format="json",
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )

        # SUSPEND with valid reason auto-declines PENDING incoming requests & logs TUTOR_SUSPENDED
        susp_res = coord_client.patch(
            f"/api/coordinator/tutors/{applicant.pk}/review/",
            {"action": "SUSPEND", "reason": "Missed two scheduled sessions without notice."},
            format="json",
        )
        assert susp_res.status_code == status.HTTP_200_OK
        assert susp_res.json()["tutor_status"] == "SUSPENDED"

        pending_req.refresh_from_db()
        accepted_req.refresh_from_db()
        assert pending_req.status == TutoringRequest.Status.DECLINED
        assert pending_req.decision_reason == "Tutor suspended by coordinator."
        assert accepted_req.status == TutoringRequest.Status.ACCEPTED

        susp_log = AuditLog.objects.get(
            action="TUTOR_SUSPENDED",
            entity_name="TutorProfile",
            entity_id=str(applicant.pk),
        )
        assert susp_log.metadata["auto_declined_requests"] == 1

        # REACTIVATE from SUSPENDED -> APPROVED & logs TUTOR_REACTIVATED
        react_res = coord_client.patch(
            f"/api/coordinator/tutors/{applicant.pk}/review/",
            {"action": "REACTIVATE", "reason": "Completed coordinator check-in."},
            format="json",
        )
        assert react_res.status_code == status.HTTP_200_OK
        assert react_res.json()["tutor_status"] == "APPROVED"

        assert AuditLog.objects.filter(
            action="TUTOR_REACTIVATED",
            entity_name="TutorProfile",
            entity_id=str(applicant.pk),
        ).exists()

        # Stale REACTIVATE when already APPROVED -> 409
        stale_react = coord_client.patch(
            f"/api/coordinator/tutors/{applicant.pk}/review/",
            {"action": "REACTIVATE"},
            format="json",
        )
        assert stale_react.status_code == status.HTTP_409_CONFLICT
        assert stale_react.json()["code"] == "INVALID_STATUS_TRANSITION"

    def test_coordinator_approve_all_pending_offerings_shortcut(self):
        coord = _make_user("coord_all@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        applicant = _make_user("cand_all@mmu.edu.my", tutor_status=User.TutorStatus.PENDING)
        profile = TutorProfile.objects.create(user=applicant, bio="Bio", statement="Stmt")
        s1 = Subject.objects.create(code="CSC1001", title="Intro CS", department="FCI")
        s2 = Subject.objects.create(code="CSC1002", title="OOP", department="FCI")
        TutorSubjectOffering.objects.create(tutor=profile, subject=s1, achieved_grade="A+")
        TutorSubjectOffering.objects.create(tutor=profile, subject=s2, achieved_grade="A")

        res = _client_for(coord).patch(
            f"/api/coordinator/tutors/{applicant.pk}/review/",
            {"action": "APPROVE", "approve_all_pending_offerings": True},
            format="json",
        )
        assert res.status_code == status.HTTP_200_OK
        assert res.json()["tutor_status"] == "APPROVED"
        assert all(o["approval_status"] == "APPROVED" for o in res.json()["offerings"])

    def test_coordinator_offering_review_approve_reject_suspended_and_stale(self):
        coord = _make_user("coord_off@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        tutor_user, tutor_profile = _make_approved_tutor("tutor_off@mmu.edu.my")
        s1 = Subject.objects.create(code="CSC3101", title="AI", department="FCI")
        s2 = Subject.objects.create(code="CSC3102", title="OS", department="FCI")
        s3 = Subject.objects.create(code="CSC3103", title="Networks", department="FCI")

        o1 = TutorSubjectOffering.objects.create(
            tutor=tutor_profile, subject=s1, achieved_grade="A"
        )
        o2 = TutorSubjectOffering.objects.create(
            tutor=tutor_profile, subject=s2, achieved_grade="B"
        )
        o3 = TutorSubjectOffering.objects.create(
            tutor=tutor_profile, subject=s3, achieved_grade="A-"
        )

        coord_client = _client_for(coord)

        # Non-coordinator forbidden
        assert (
            _client_for(tutor_user)
            .patch(
                f"/api/coordinator/offerings/{o1.pk}/review/",
                {"approval_status": "APPROVED"},
                format="json",
            )
            .status_code
            == status.HTTP_403_FORBIDDEN
        )

        # Approve o1 -> 200 + OFFERING_APPROVED AuditLog
        app_res = coord_client.patch(
            f"/api/coordinator/offerings/{o1.pk}/review/",
            {"approval_status": "APPROVED", "reason": "Verified grade A."},
            format="json",
        )
        assert app_res.status_code == status.HTTP_200_OK
        assert app_res.json()["approval_status"] == "APPROVED"
        assert app_res.json()["reviewed_by_id"] == coord.pk
        assert AuditLog.objects.filter(
            action="OFFERING_APPROVED",
            entity_name="TutorSubjectOffering",
            entity_id=str(o1.pk),
        ).exists()

        # Stale review on already APPROVED offering -> 409 OFFERING_NOT_PENDING
        stale_res = coord_client.patch(
            f"/api/coordinator/offerings/{o1.pk}/review/",
            {"approval_status": "REJECTED", "reason": "Too late"},
            format="json",
        )
        assert stale_res.status_code == status.HTTP_409_CONFLICT
        assert stale_res.json()["code"] == "OFFERING_NOT_PENDING"

        # Reject without reason -> 400
        assert (
            coord_client.patch(
                f"/api/coordinator/offerings/{o2.pk}/review/",
                {"approval_status": "REJECTED", "reason": "  "},
                format="json",
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )

        # Reject with reason -> 200 + OFFERING_REJECTED AuditLog
        rej_res = coord_client.patch(
            f"/api/coordinator/offerings/{o2.pk}/review/",
            {"approval_status": "REJECTED", "reason": "Grade B below required A-."},
            format="json",
        )
        assert rej_res.status_code == status.HTTP_200_OK
        assert rej_res.json()["approval_status"] == "REJECTED"
        assert rej_res.json()["review_reason"] == "Grade B below required A-."
        assert AuditLog.objects.filter(
            action="OFFERING_REJECTED",
            entity_name="TutorSubjectOffering",
            entity_id=str(o2.pk),
        ).exists()

        # Suspend tutor -> reviewing remaining pending offering o3 returns 409 TUTOR_SUSPENDED
        tutor_user.tutor_status = User.TutorStatus.SUSPENDED
        tutor_user.save(update_fields=["tutor_status"])
        susp_off_res = coord_client.patch(
            f"/api/coordinator/offerings/{o3.pk}/review/",
            {"approval_status": "APPROVED"},
            format="json",
        )
        assert susp_off_res.status_code == status.HTTP_409_CONFLICT
        assert susp_off_res.json()["code"] == "TUTOR_SUSPENDED"


# ---------------------------------------------------------------------------
# 4. PostgreSQL Row-Locking Concurrency Tests (select_for_update)
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
class TestCoordinatorReviewConcurrency:
    def test_concurrent_tutor_reviews_serialize_and_reject_stale_with_409(self):
        coord1 = _make_user("conc_c1@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        coord2 = _make_user("conc_c2@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        applicant = _make_user("conc_app@mmu.edu.my", tutor_status=User.TutorStatus.PENDING)
        profile = TutorProfile.objects.create(user=applicant, bio="Bio", statement="Stmt")
        subj = Subject.objects.create(code="CON1001", title="Concurrency", department="FCI")
        TutorSubjectOffering.objects.create(tutor=profile, subject=subj, achieved_grade="A+")

        barrier = Barrier(2)

        def _run_approve():
            try:
                barrier.wait(timeout=5)
                review_tutor(
                    actor=coord1,
                    user_id=applicant.pk,
                    action="APPROVE",
                    approve_all_pending_offerings=True,
                )
                return "ok"
            except ConflictError as exc:
                return f"conflict:{exc.get_codes()}"
            finally:
                connections.close_all()

        def _run_reject():
            try:
                barrier.wait(timeout=5)
                review_tutor(
                    actor=coord2,
                    user_id=applicant.pk,
                    action="REJECT",
                    reason="Concurrent rejection",
                )
                return "ok"
            except ConflictError as exc:
                return f"conflict:{exc.get_codes()}"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_run_approve)
            f2 = pool.submit(_run_reject)
            results = [f1.result(), f2.result()]

        assert results.count("ok") == 1
        assert any(r.startswith("conflict:") for r in results)
        # Exactly one final decision audit log recorded
        decision_logs = AuditLog.objects.filter(
            entity_name="TutorProfile",
            entity_id=str(applicant.pk),
            action__in=["TUTOR_APPROVED", "TUTOR_REJECTED"],
        )
        assert decision_logs.count() == 1

    def test_concurrent_offering_reviews_serialize_and_reject_stale_with_409(self):
        coord1 = _make_user("conc_oc1@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        coord2 = _make_user("conc_oc2@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        _, profile = _make_approved_tutor("conc_otutor@mmu.edu.my")
        subj = Subject.objects.create(code="CON2002", title="Distributed", department="FCI")
        offering = TutorSubjectOffering.objects.create(
            tutor=profile, subject=subj, achieved_grade="A"
        )

        barrier = Barrier(2)

        def _worker(actor: User, decision: str, reason: str):
            try:
                barrier.wait(timeout=5)
                review_offering(
                    actor=actor,
                    offering_id=offering.pk,
                    approval_status=decision,
                    reason=reason,
                )
                return "ok"
            except ConflictError as exc:
                return f"conflict:{exc.get_codes()}"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_worker, coord1, TutorSubjectOffering.ApprovalStatus.APPROVED, "")
            f2 = pool.submit(
                _worker, coord2, TutorSubjectOffering.ApprovalStatus.REJECTED, "Needs review"
            )
            results = [f1.result(), f2.result()]

        assert results.count("ok") == 1
        assert any(r.startswith("conflict:") for r in results)
        assert (
            AuditLog.objects.filter(
                entity_name="TutorSubjectOffering",
                entity_id=str(offering.pk),
                action__in=["OFFERING_APPROVED", "OFFERING_REJECTED"],
            ).count()
            == 1
        )
