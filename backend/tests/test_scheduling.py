"""Scheduling module tests: timetables, availability, slots, requests, and GiST sessions."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.db import DatabaseError
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from apps.accounts.models import AuditLog, User
from apps.catalog.models import Subject, Topic, TutorProfile, TutorSubjectOffering
from apps.diagnostics.models import (
    DiagnosticQuiz,
    QuizAnswer,
    QuizAttempt,
    QuizOption,
    QuizQuestion,
)
from apps.progress.models import Attendance, TutorEvaluation
from apps.scheduling.models import (
    DayOfWeek,
    TutorAvailability,
    TutoringRequest,
    TutoringSession,
    WeeklyClassBlock,
)
from apps.scheduling.selectors import (
    compute_available_slots,
    compute_available_slots_batch,
    get_tutor_weekly_booked_hours,
    get_tutors_weekly_booked_hours_batch,
)

KL_TZ = ZoneInfo("Asia/Kuala_Lumpur")
TEST_PASSWORD = "UniPeerStrong123!"


def _next_weekday(base_date: date, weekday: int, *, weeks_ahead: int = 0) -> date:
    days_ahead = (weekday - base_date.weekday()) % 7
    if days_ahead == 0:
        days_ahead = 7
    return base_date + timedelta(days=days_ahead + weeks_ahead * 7)


def _future_monday(weeks_ahead: int = 2) -> date:
    """Return a Monday strictly in the future (at least 2 weeks ahead) in KL time."""
    today = timezone.localdate()
    return _next_weekday(today, DayOfWeek.MONDAY, weeks_ahead=weeks_ahead)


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
    *,
    full_name: str = "Approved Tutor",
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
    profile = TutorProfile.objects.create(
        user=user,
        bio="Peer tutor bio",
        statement="Happy to help",
        max_weekly_hours=max_weekly_hours,
    )
    return user, profile


def _make_subject_and_topics(
    code: str = "CSC2104",
    title: str = "Data Structures and Algorithms",
) -> tuple[Subject, Topic, Topic]:
    subject = Subject.objects.create(
        code=code,
        title=title,
        department="Faculty of Computing and Informatics",
        is_active=True,
    )
    topic1 = Topic.objects.create(
        subject=subject,
        name="Binary Search Trees",
        difficulty=Topic.Difficulty.MEDIUM,
    )
    topic2 = Topic.objects.create(
        subject=subject,
        name="Graph Traversal",
        difficulty=Topic.Difficulty.HARD,
    )
    return subject, topic1, topic2


def _approve_offering(
    tutor: TutorProfile,
    subject: Subject,
    *,
    approval_status: str = TutorSubjectOffering.ApprovalStatus.APPROVED,
) -> TutorSubjectOffering:
    return TutorSubjectOffering.objects.create(
        tutor=tutor,
        subject=subject,
        achieved_grade=TutorSubjectOffering.AchievedGrade.A,
        approval_status=approval_status,
    )


def _auth_client(user: User) -> APIClient:
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _create_direct_session(
    *,
    student: User,
    tutor: TutorProfile,
    subject: Subject,
    start_at: datetime,
    end_at: datetime,
    session_status: str = TutoringSession.Status.SCHEDULED,
    topic: Topic | None = None,
) -> TutoringSession:
    req = TutoringRequest.objects.create(
        student=student,
        tutor=tutor,
        subject=subject,
        topic=topic,
        learning_need="Direct seeded session",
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
# 1. Timetable Blocks CRUD, GiST Overlap & Future Session Guard
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestWeeklyClassBlocks:
    def test_crud_ordering_validation_and_gist_overlap(self):
        student = _make_user("tt_student@mmu.edu.my", full_name="Timetable Student")
        client = _auth_client(student)

        # Create out of order: Wednesday first, then Monday afternoon, then Monday morning
        r_wed = client.post(
            "/api/timetable/blocks/",
            {
                "day_of_week": DayOfWeek.WEDNESDAY,
                "start_time": "10:00:00",
                "end_time": "12:00:00",
                "label": "CSE6214 Tutorial",
            },
            format="json",
        )
        assert r_wed.status_code == status.HTTP_201_CREATED

        r_mon_pm = client.post(
            "/api/timetable/blocks/",
            {
                "day_of_week": DayOfWeek.MONDAY,
                "start_time": "11:00:00",
                "end_time": "13:00:00",
                "label": "CSC2104 Lab",
            },
            format="json",
        )
        assert r_mon_pm.status_code == status.HTTP_201_CREATED

        # Back-to-back [09:00, 11:00) adjacent to [11:00, 13:00) succeeds
        r_mon_am = client.post(
            "/api/timetable/blocks/",
            {
                "day_of_week": DayOfWeek.MONDAY,
                "start_time": "09:00:00",
                "end_time": "11:00:00",
                "label": "CSC2104 Lecture",
            },
            format="json",
        )
        assert r_mon_am.status_code == status.HTTP_201_CREATED
        mon_am_id = r_mon_am.json()["id"]

        # List is ordered by day_of_week, start_time
        list_res = client.get("/api/timetable/blocks/")
        assert list_res.status_code == status.HTTP_200_OK
        results = list_res.json()["results"]
        assert [(b["day_of_week"], b["start_time"]) for b in results] == [
            (DayOfWeek.MONDAY, "09:00:00"),
            (DayOfWeek.MONDAY, "11:00:00"),
            (DayOfWeek.WEDNESDAY, "10:00:00"),
        ]

        # Invalid time order & blank label rejected -> 400
        bad_time = client.post(
            "/api/timetable/blocks/",
            {
                "day_of_week": DayOfWeek.FRIDAY,
                "start_time": "14:00:00",
                "end_time": "14:00:00",
                "label": "Zero length",
            },
            format="json",
        )
        assert bad_time.status_code == status.HTTP_400_BAD_REQUEST

        bad_label = client.post(
            "/api/timetable/blocks/",
            {
                "day_of_week": DayOfWeek.FRIDAY,
                "start_time": "14:00:00",
                "end_time": "15:00:00",
                "label": "   ",
            },
            format="json",
        )
        assert bad_label.status_code == status.HTTP_400_BAD_REQUEST

        # PG 19 btree_gist rejects overlapping create -> 409 SCHEDULING_CONFLICT
        overlap_create = client.post(
            "/api/timetable/blocks/",
            {
                "day_of_week": DayOfWeek.MONDAY,
                "start_time": "10:30:00",
                "end_time": "11:30:00",
                "label": "Overlap Class",
            },
            format="json",
        )
        assert overlap_create.status_code == status.HTTP_409_CONFLICT
        assert overlap_create.json()["code"] == "SCHEDULING_CONFLICT"
        assert overlap_create.json()["errors"]["constraint"] == "excl_weekly_class_block_overlap"

        # PATCH into overlap rejected -> 409 SCHEDULING_CONFLICT
        overlap_patch = client.patch(
            f"/api/timetable/blocks/{mon_am_id}/",
            {"end_time": "11:30:00"},
            format="json",
        )
        assert overlap_patch.status_code == status.HTTP_409_CONFLICT
        assert overlap_patch.json()["code"] == "SCHEDULING_CONFLICT"

        # Valid PATCH label & delete succeed
        ok_patch = client.patch(
            f"/api/timetable/blocks/{mon_am_id}/",
            {"label": "CSC2104 Updated Lecture"},
            format="json",
        )
        assert ok_patch.status_code == status.HTTP_200_OK
        assert ok_patch.json()["label"] == "CSC2104 Updated Lecture"

        del_res = client.delete(f"/api/timetable/blocks/{mon_am_id}/")
        assert del_res.status_code == status.HTTP_204_NO_CONTENT

    def test_class_block_conflicts_with_future_scheduled_session_for_student_and_tutor(self):
        student = _make_user("tt_sess_student@mmu.edu.my")
        tutor_user, tutor = _make_approved_tutor("tt_sess_tutor@mmu.edu.my")
        subject, _, _ = _make_subject_and_topics()

        future_mon = _future_monday()
        sess_start = datetime.combine(future_mon, time(14, 0), tzinfo=KL_TZ)
        sess_end = datetime.combine(future_mon, time(15, 0), tzinfo=KL_TZ)
        session = _create_direct_session(
            student=student,
            tutor=tutor,
            subject=subject,
            start_at=sess_start,
            end_at=sess_end,
        )

        # Both student AND tutor are blocked from adding a colliding Monday class block
        for actor in (student, tutor_user):
            client = _auth_client(actor)
            res = client.post(
                "/api/timetable/blocks/",
                {
                    "day_of_week": DayOfWeek.MONDAY,
                    "start_time": "13:30:00",
                    "end_time": "14:30:00",
                    "label": "Conflicting Lecture",
                },
                format="json",
            )
            assert res.status_code == status.HTTP_409_CONFLICT
            assert res.json()["code"] == "SCHEDULING_CONFLICT"
            assert "cancel" in res.json()["detail"].lower()
            assert session.pk in res.json()["errors"]["conflicting_session_ids"]

        # Updating an existing non-conflicting block to collide with the session also returns 409
        student_client = _auth_client(student)
        safe_block = student_client.post(
            "/api/timetable/blocks/",
            {
                "day_of_week": DayOfWeek.TUESDAY,
                "start_time": "09:00:00",
                "end_time": "10:00:00",
                "label": "Tuesday Lab",
            },
            format="json",
        )
        assert safe_block.status_code == status.HTTP_201_CREATED
        block_id = safe_block.json()["id"]

        bad_move = student_client.patch(
            f"/api/timetable/blocks/{block_id}/",
            {
                "day_of_week": DayOfWeek.MONDAY,
                "start_time": "14:00:00",
                "end_time": "16:00:00",
            },
            format="json",
        )
        assert bad_move.status_code == status.HTTP_409_CONFLICT
        assert bad_move.json()["code"] == "SCHEDULING_CONFLICT"

        # Back-to-back [15:00, 16:00) on Monday is allowed
        adjacent = student_client.post(
            "/api/timetable/blocks/",
            {
                "day_of_week": DayOfWeek.MONDAY,
                "start_time": "15:00:00",
                "end_time": "16:00:00",
                "label": "Adjacent Lab",
            },
            format="json",
        )
        assert adjacent.status_code == status.HTTP_201_CREATED

        # Once the session is cancelled, adding [14:00, 15:00) succeeds
        session.status = TutoringSession.Status.CANCELLED
        session.save(update_fields=["status"])
        now_ok = student_client.post(
            "/api/timetable/blocks/",
            {
                "day_of_week": DayOfWeek.MONDAY,
                "start_time": "14:00:00",
                "end_time": "15:00:00",
                "label": "Freed Slot Lecture",
            },
            format="json",
        )
        assert now_ok.status_code == status.HTTP_201_CREATED

    def test_timetable_rbac_owner_vs_other_vs_admin(self):
        owner = _make_user("tt_owner@mmu.edu.my")
        other = _make_user("tt_other@mmu.edu.my")
        admin = _make_user("tt_admin@mmu.edu.my", base_role=User.BaseRole.ADMIN)

        block = WeeklyClassBlock.objects.create(
            user=owner,
            day_of_week=DayOfWeek.THURSDAY,
            start_time=time(9, 0),
            end_time=time(11, 0),
            label="Owner Class",
        )

        # Unauthenticated blocked
        anon = APIClient()
        assert anon.get("/api/timetable/blocks/").status_code in (401, 403)

        # Non-owner student gets 403
        other_client = _auth_client(other)
        assert other_client.patch(
            f"/api/timetable/blocks/{block.pk}/",
            {"label": "Hijacked"},
            format="json",
        ).status_code == status.HTTP_403_FORBIDDEN
        assert other_client.delete(
            f"/api/timetable/blocks/{block.pk}/"
        ).status_code == status.HTTP_403_FORBIDDEN

        # Admin can update & delete via IsOwnerOrAdmin
        admin_client = _auth_client(admin)
        admin_patch = admin_client.patch(
            f"/api/timetable/blocks/{block.pk}/",
            {"label": "Admin Adjusted"},
            format="json",
        )
        assert admin_patch.status_code == status.HTTP_200_OK
        assert admin_patch.json()["label"] == "Admin Adjusted"
        assert admin_client.delete(
            f"/api/timetable/blocks/{block.pk}/"
        ).status_code == status.HTTP_204_NO_CONTENT


# ---------------------------------------------------------------------------
# 2. Tutor Availability CRUD, Pause/Resume & Shadowing Guard
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestTutorAvailability:
    def test_availability_crud_pause_resume_and_gist_overlap(self):
        tutor_user, tutor = _make_approved_tutor("avail_t1@mmu.edu.my")
        student = _make_user("avail_s1@mmu.edu.my")
        subject, _, _ = _make_subject_and_topics()

        client = _auth_client(tutor_user)
        r1 = client.post(
            "/api/tutors/me/availability/",
            {
                "day_of_week": DayOfWeek.TUESDAY,
                "start_time": "14:00:00",
                "end_time": "17:00:00",
            },
            format="json",
        )
        assert r1.status_code == status.HTTP_201_CREATED
        avail_id = r1.json()["id"]
        assert r1.json()["is_active"] is True

        # Overlapping active window -> PG 19 GiST 409 SCHEDULING_CONFLICT
        r_overlap = client.post(
            "/api/tutors/me/availability/",
            {
                "day_of_week": DayOfWeek.TUESDAY,
                "start_time": "16:00:00",
                "end_time": "18:00:00",
                "is_active": True,
            },
            format="json",
        )
        assert r_overlap.status_code == status.HTTP_409_CONFLICT
        assert r_overlap.json()["code"] == "SCHEDULING_CONFLICT"
        assert (
            r_overlap.json()["errors"]["constraint"]
            == "excl_tutor_availability_active_overlap"
        )

        # Confirm a scheduled session inside the window, then pause the window
        future_tue = _future_monday() + timedelta(days=1)
        session = _create_direct_session(
            student=student,
            tutor=tutor,
            subject=subject,
            start_at=datetime.combine(future_tue, time(14, 0), tzinfo=KL_TZ),
            end_at=datetime.combine(future_tue, time(15, 0), tzinfo=KL_TZ),
        )

        r_pause = client.patch(
            f"/api/tutors/me/availability/{avail_id}/",
            {"is_active": False},
            format="json",
        )
        assert r_pause.status_code == status.HTTP_200_OK
        assert r_pause.json()["is_active"] is False

        # Confirmed SCHEDULED session is untouched by pause
        session.refresh_from_db()
        assert session.status == TutoringSession.Status.SCHEDULED

        # Create a new active window overlapping the paused one -> allowed
        r_new_active = client.post(
            "/api/tutors/me/availability/",
            {
                "day_of_week": DayOfWeek.TUESDAY,
                "start_time": "15:00:00",
                "end_time": "18:00:00",
                "is_active": True,
            },
            format="json",
        )
        assert r_new_active.status_code == status.HTTP_201_CREATED
        new_active_id = r_new_active.json()["id"]

        # Resuming the paused window while overlapping active window -> PG 19 GiST 409
        r_resume_conflict = client.patch(
            f"/api/tutors/me/availability/{avail_id}/",
            {"is_active": True},
            format="json",
        )
        assert r_resume_conflict.status_code == status.HTTP_409_CONFLICT
        assert r_resume_conflict.json()["code"] == "SCHEDULING_CONFLICT"

        # Delete the overlapping active window, then resume succeeds
        assert client.delete(
            f"/api/tutors/me/availability/{new_active_id}/"
        ).status_code == status.HTTP_204_NO_CONTENT
        r_resume_ok = client.patch(
            f"/api/tutors/me/availability/{avail_id}/",
            {"is_active": True},
            format="json",
        )
        assert r_resume_ok.status_code == status.HTTP_200_OK
        assert r_resume_ok.json()["is_active"] is True

    def test_availability_rejects_full_shadowing_but_allows_partial_overlap(self):
        tutor_user, _ = _make_approved_tutor("avail_shadow@mmu.edu.my")
        # Two adjacent class blocks covering [09:00, 11:00) on Monday
        WeeklyClassBlock.objects.create(
            user=tutor_user,
            day_of_week=DayOfWeek.MONDAY,
            start_time=time(9, 0),
            end_time=time(10, 0),
            label="Block 1",
        )
        WeeklyClassBlock.objects.create(
            user=tutor_user,
            day_of_week=DayOfWeek.MONDAY,
            start_time=time(10, 0),
            end_time=time(11, 0),
            label="Block 2",
        )

        client = _auth_client(tutor_user)
        # 100% shadowed across both adjacent blocks -> 409
        fully_shadowed = client.post(
            "/api/tutors/me/availability/",
            {
                "day_of_week": DayOfWeek.MONDAY,
                "start_time": "09:30:00",
                "end_time": "10:30:00",
                "is_active": True,
            },
            format="json",
        )
        assert fully_shadowed.status_code == status.HTTP_409_CONFLICT
        assert fully_shadowed.json()["code"] == "SCHEDULING_CONFLICT"

        # Paused window that is shadowed is allowed, but resuming it is rejected
        paused_shadowed = client.post(
            "/api/tutors/me/availability/",
            {
                "day_of_week": DayOfWeek.MONDAY,
                "start_time": "09:00:00",
                "end_time": "11:00:00",
                "is_active": False,
            },
            format="json",
        )
        assert paused_shadowed.status_code == status.HTTP_201_CREATED
        paused_id = paused_shadowed.json()["id"]

        resume_shadowed = client.patch(
            f"/api/tutors/me/availability/{paused_id}/",
            {"is_active": True},
            format="json",
        )
        assert resume_shadowed.status_code == status.HTTP_409_CONFLICT

        # Partial overlap [10:00, 13:00) leaves [11:00, 13:00) uncovered -> allowed!
        partial_ok = client.post(
            "/api/tutors/me/availability/",
            {
                "day_of_week": DayOfWeek.MONDAY,
                "start_time": "10:00:00",
                "end_time": "13:00:00",
                "is_active": True,
            },
            format="json",
        )
        assert partial_ok.status_code == status.HTTP_201_CREATED

    def test_availability_rbac(self):
        student = _make_user("avail_rbac_s@mmu.edu.my")
        pending_user, _ = _make_approved_tutor(
            "avail_rbac_pend@mmu.edu.my",
            tutor_status=User.TutorStatus.PENDING,
        )
        coord = _make_user("avail_rbac_c@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        tutor1_user, tutor1 = _make_approved_tutor("avail_rbac_t1@mmu.edu.my")
        tutor2_user, _ = _make_approved_tutor("avail_rbac_t2@mmu.edu.my")

        avail = TutorAvailability.objects.create(
            tutor=tutor1,
            day_of_week=DayOfWeek.FRIDAY,
            start_time=time(10, 0),
            end_time=time(12, 0),
        )

        for forbidden_user in (student, pending_user, coord):
            c = _auth_client(forbidden_user)
            assert c.get("/api/tutors/me/availability/").status_code == status.HTTP_403_FORBIDDEN
            assert c.post(
                "/api/tutors/me/availability/",
                {
                    "day_of_week": DayOfWeek.FRIDAY,
                    "start_time": "10:00:00",
                    "end_time": "12:00:00",
                },
                format="json",
            ).status_code == status.HTTP_403_FORBIDDEN

        # Another approved tutor cannot touch tutor1's availability
        t2_client = _auth_client(tutor2_user)
        assert t2_client.patch(
            f"/api/tutors/me/availability/{avail.pk}/",
            {"is_active": False},
            format="json",
        ).status_code == status.HTTP_404_NOT_FOUND
        assert t2_client.delete(
            f"/api/tutors/me/availability/{avail.pk}/"
        ).status_code == status.HTTP_404_NOT_FOUND


# ---------------------------------------------------------------------------
# 3. Weekly Booked Hours & Conflict-Free Slot Engine
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestSlotEngineAndWeeklyHours:
    def test_weekly_booked_hours_sums_scheduled_and_completed_only(self):
        student = _make_user("hrs_student@mmu.edu.my")
        _, tutor = _make_approved_tutor("hrs_tutor@mmu.edu.my", max_weekly_hours=10)
        subject, _, _ = _make_subject_and_topics()

        week_mon = _future_monday(weeks_ahead=2)
        next_week_mon = week_mon + timedelta(days=7)

        # 1.5h SCHEDULED in target ISO week
        _create_direct_session(
            student=student,
            tutor=tutor,
            subject=subject,
            start_at=datetime.combine(week_mon, time(10, 0), tzinfo=KL_TZ),
            end_at=datetime.combine(week_mon, time(11, 30), tzinfo=KL_TZ),
            session_status=TutoringSession.Status.SCHEDULED,
        )
        # 1.0h COMPLETED in target ISO week
        _create_direct_session(
            student=student,
            tutor=tutor,
            subject=subject,
            start_at=datetime.combine(week_mon + timedelta(days=2), time(14, 0), tzinfo=KL_TZ),
            end_at=datetime.combine(week_mon + timedelta(days=2), time(15, 0), tzinfo=KL_TZ),
            session_status=TutoringSession.Status.COMPLETED,
        )
        # 2.0h CANCELLED in target ISO week -> ignored
        _create_direct_session(
            student=student,
            tutor=tutor,
            subject=subject,
            start_at=datetime.combine(week_mon + timedelta(days=3), time(14, 0), tzinfo=KL_TZ),
            end_at=datetime.combine(week_mon + timedelta(days=3), time(16, 0), tzinfo=KL_TZ),
            session_status=TutoringSession.Status.CANCELLED,
        )
        # 1.0h SCHEDULED in NEXT ISO week -> ignored for week_mon
        _create_direct_session(
            student=student,
            tutor=tutor,
            subject=subject,
            start_at=datetime.combine(next_week_mon, time(10, 0), tzinfo=KL_TZ),
            end_at=datetime.combine(next_week_mon, time(11, 0), tzinfo=KL_TZ),
            session_status=TutoringSession.Status.SCHEDULED,
        )

        # Any day inside target ISO week returns 2.5 hours
        assert get_tutor_weekly_booked_hours(tutor.pk, week_mon) == 2.5
        assert get_tutor_weekly_booked_hours(tutor.pk, week_mon + timedelta(days=6)) == 2.5
        assert get_tutor_weekly_booked_hours(tutor.pk, next_week_mon) == 1.0

    def test_slot_engine_carving_capacity_pending_and_validation(self):
        student = _make_user("slot_s1@mmu.edu.my")
        other_student = _make_user("slot_s2@mmu.edu.my")
        tutor_user, tutor = _make_approved_tutor("slot_t1@mmu.edu.my", max_weekly_hours=2)
        _, other_tutor = _make_approved_tutor("slot_t2@mmu.edu.my", max_weekly_hours=10)
        subject, _, _ = _make_subject_and_topics()

        # Tutor active Monday 10:00-16:00 (6h), plus paused Tuesday 10:00-12:00 (ignored)
        TutorAvailability.objects.create(
            tutor=tutor,
            day_of_week=DayOfWeek.MONDAY,
            start_time=time(10, 0),
            end_time=time(16, 0),
            is_active=True,
        )
        TutorAvailability.objects.create(
            tutor=tutor,
            day_of_week=DayOfWeek.TUESDAY,
            start_time=time(10, 0),
            end_time=time(12, 0),
            is_active=False,
        )

        # Tutor class block Monday 10:00-11:00; Student class block Monday 12:00-13:00
        WeeklyClassBlock.objects.create(
            user=tutor_user,
            day_of_week=DayOfWeek.MONDAY,
            start_time=time(10, 0),
            end_time=time(11, 0),
            label="Tutor Lecture",
        )
        WeeklyClassBlock.objects.create(
            user=student,
            day_of_week=DayOfWeek.MONDAY,
            start_time=time(12, 0),
            end_time=time(13, 0),
            label="Student Lab",
        )

        week1_mon = _future_monday(weeks_ahead=2)
        week2_mon = week1_mon + timedelta(days=7)

        # Week 1: Tutor already has 1.0h SCHEDULED on Mon 13:00-14:00 (max=2h, so 1h left!)
        _create_direct_session(
            student=other_student,
            tutor=tutor,
            subject=subject,
            start_at=datetime.combine(week1_mon, time(13, 0), tzinfo=KL_TZ),
            end_at=datetime.combine(week1_mon, time(14, 0), tzinfo=KL_TZ),
        )
        # Student's own PENDING request on Mon 14:00-15:00 -> subtracted
        TutoringRequest.objects.create(
            student=student,
            tutor=other_tutor,
            subject=subject,
            learning_need="Student pending elsewhere",
            requested_start_at=datetime.combine(week1_mon, time(14, 0), tzinfo=KL_TZ),
            requested_end_at=datetime.combine(week1_mon, time(15, 0), tzinfo=KL_TZ),
            status=TutoringRequest.Status.PENDING,
        )
        # ANOTHER student's PENDING request on Mon 15:00-16:00 -> NOT subtracted!
        TutoringRequest.objects.create(
            student=other_student,
            tutor=tutor,
            subject=subject,
            learning_need="Competing pending",
            requested_start_at=datetime.combine(week1_mon, time(15, 0), tzinfo=KL_TZ),
            requested_end_at=datetime.combine(week1_mon, time(16, 0), tzinfo=KL_TZ),
            status=TutoringRequest.Status.PENDING,
        )

        # On week1_mon, remaining 60-min slots should be ONLY [11:00-12:00) and [15:00-16:00)
        client = _auth_client(student)
        res = client.get(
            "/api/scheduling/slots/",
            {
                "tutor_id": tutor.pk,
                "date_from": week1_mon.isoformat(),
                "date_to": (week1_mon + timedelta(days=1)).isoformat(),
                "duration_minutes": 60,
            },
        )
        assert res.status_code == status.HTTP_200_OK
        body = res.json()
        assert body["tutor_id"] == tutor.pk
        assert body["timezone"] == "Asia/Kuala_Lumpur"
        assert body["duration_minutes"] == 60
        assert [(s["start_at"], s["end_at"], s["date"]) for s in body["slots"]] == [
            (
                f"{week1_mon.isoformat()}T11:00:00+08:00",
                f"{week1_mon.isoformat()}T12:00:00+08:00",
                week1_mon.isoformat(),
            ),
            (
                f"{week1_mon.isoformat()}T15:00:00+08:00",
                f"{week1_mon.isoformat()}T16:00:00+08:00",
                week1_mon.isoformat(),
            ),
        ]

        # With duration_minutes=90 (1.5h), week 1 has only 1.0h left -> week 1 skipped,
        # while week 2 (0h booked) yields [13:00-14:30) and [14:30-16:00)!
        res_90 = client.get(
            "/api/scheduling/slots/",
            {
                "tutor_id": tutor.pk,
                "date_from": week1_mon.isoformat(),
                "date_to": week2_mon.isoformat(),
                "duration_minutes": 90,
            },
        )
        assert res_90.status_code == status.HTTP_200_OK
        slots_90 = res_90.json()["slots"]
        assert all(s["date"] == week2_mon.isoformat() for s in slots_90)
        assert len(slots_90) == 2

        # Validation errors: date_from > date_to, > 14 days, bad duration, suspended tutor
        assert client.get(
            "/api/scheduling/slots/",
            {
                "tutor_id": tutor.pk,
                "date_from": week2_mon.isoformat(),
                "date_to": week1_mon.isoformat(),
            },
        ).status_code == status.HTTP_400_BAD_REQUEST

        # 14 inclusive days (day 0..day 13) allowed; 15 days (day 0..day 14) rejected
        assert client.get(
            "/api/scheduling/slots/",
            {
                "tutor_id": tutor.pk,
                "date_from": week1_mon.isoformat(),
                "date_to": (week1_mon + timedelta(days=13)).isoformat(),
            },
        ).status_code == status.HTTP_200_OK
        assert client.get(
            "/api/scheduling/slots/",
            {
                "tutor_id": tutor.pk,
                "date_from": week1_mon.isoformat(),
                "date_to": (week1_mon + timedelta(days=14)).isoformat(),
            },
        ).status_code == status.HTTP_400_BAD_REQUEST

        assert client.get(
            "/api/scheduling/slots/",
            {
                "tutor_id": tutor.pk,
                "date_from": week1_mon.isoformat(),
                "date_to": week1_mon.isoformat(),
                "duration_minutes": 45,
            },
        ).status_code == status.HTTP_400_BAD_REQUEST

        _, suspended_tutor = _make_approved_tutor(
            "slot_suspended@mmu.edu.my",
            tutor_status=User.TutorStatus.SUSPENDED,
        )
        assert client.get(
            "/api/scheduling/slots/",
            {
                "tutor_id": suspended_tutor.pk,
                "date_from": week1_mon.isoformat(),
                "date_to": week1_mon.isoformat(),
            },
        ).status_code == status.HTTP_400_BAD_REQUEST

    def test_slot_engine_excludes_past_slots(self):
        student = _make_user("past_slot_s@mmu.edu.my")
        _, tutor = _make_approved_tutor("past_slot_t@mmu.edu.my")
        yesterday = timezone.localdate() - timedelta(days=1)
        TutorAvailability.objects.create(
            tutor=tutor,
            day_of_week=yesterday.weekday(),
            start_time=time(9, 0),
            end_time=time(17, 0),
            is_active=True,
        )
        slots = compute_available_slots(
            tutor_id=tutor.pk,
            student_id=student.pk,
            date_from=yesterday,
            date_to=yesterday,
            duration_minutes=60,
        )
        assert slots == []


# ---------------------------------------------------------------------------
# 4. Tutoring Requests, Open -> Target -> Accept, Auto-Expire & Real PG 19 GiST
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestTutoringRequestsAndGiSTAcceptance:
    def test_open_to_targeted_to_accepted_and_auto_expire_competing_requests(self, monkeypatch):
        student1 = _make_user("req_s1@mmu.edu.my", full_name="Student One")
        student2 = _make_user("req_s2@mmu.edu.my", full_name="Student Two")
        tutor1_user, tutor1 = _make_approved_tutor("req_t1@mmu.edu.my", full_name="Tutor One")
        tutor2_user, tutor2 = _make_approved_tutor("req_t2@mmu.edu.my", full_name="Tutor Two")
        subject, topic1, _ = _make_subject_and_topics()
        _approve_offering(tutor1, subject)
        _approve_offering(tutor2, subject)

        # Both tutors available Tuesday 14:00-17:00
        for t in (tutor1, tutor2):
            TutorAvailability.objects.create(
                tutor=t,
                day_of_week=DayOfWeek.TUESDAY,
                start_time=time(14, 0),
                end_time=time(17, 0),
                is_active=True,
            )

        future_tue = _future_monday() + timedelta(days=1)
        slot1_start = datetime.combine(future_tue, time(14, 0), tzinfo=KL_TZ)
        slot1_end = datetime.combine(future_tue, time(15, 0), tzinfo=KL_TZ)
        slot2_start = datetime.combine(future_tue, time(15, 0), tzinfo=KL_TZ)
        slot2_end = datetime.combine(future_tue, time(16, 0), tzinfo=KL_TZ)

        s1_client = _auth_client(student1)
        s2_client = _auth_client(student2)
        t1_client = _auth_client(tutor1_user)

        # 1. Student 1 creates an OPEN request (UC-06)
        open_res = s1_client.post(
            "/api/tutoring/requests/",
            {
                "subject_id": subject.pk,
                "topic_id": topic1.pk,
                "learning_need": "Need help with BST rotations.",
            },
            format="json",
        )
        assert open_res.status_code == status.HTTP_201_CREATED
        open_data = open_res.json()
        assert open_data["status"] == TutoringRequest.Status.OPEN
        assert open_data["tutor_id"] is None
        req1_id = open_data["id"]

        # 2. Student 2 cannot target Student 1's OPEN request -> 403
        assert s2_client.patch(
            f"/api/tutoring/requests/{req1_id}/target/",
            {
                "tutor_id": tutor1.pk,
                "requested_start_at": slot1_start.isoformat(),
                "requested_end_at": slot1_end.isoformat(),
            },
            format="json",
        ).status_code == status.HTTP_403_FORBIDDEN

        # 3. Student 1 upgrades OPEN -> PENDING targeting Tutor 1 [14:00, 15:00)
        target_res = s1_client.patch(
            f"/api/tutoring/requests/{req1_id}/target/",
            {
                "tutor_id": tutor1.pk,
                "requested_start_at": slot1_start.isoformat(),
                "requested_end_at": slot1_end.isoformat(),
            },
            format="json",
        )
        assert target_res.status_code == status.HTTP_200_OK
        assert target_res.json()["status"] == TutoringRequest.Status.PENDING
        assert target_res.json()["tutor_id"] == tutor1.pk

        # Re-targeting an already PENDING request -> 409
        assert s1_client.patch(
            f"/api/tutoring/requests/{req1_id}/target/",
            {
                "tutor_id": tutor1.pk,
                "requested_start_at": slot2_start.isoformat(),
                "requested_end_at": slot2_end.isoformat(),
            },
            format="json",
        ).status_code == status.HTTP_409_CONFLICT

        # 4. Student 2 submits a COMPETING targeted PENDING request to Tutor 1 [14:30, 15:30)
        competing_tutor_req = s2_client.post(
            "/api/tutoring/requests/",
            {
                "subject_id": subject.pk,
                "learning_need": "Competing student request for Tutor 1",
                "tutor_id": tutor1.pk,
                "requested_start_at": (slot1_start + timedelta(minutes=30)).isoformat(),
                "requested_end_at": (slot1_end + timedelta(minutes=30)).isoformat(),
            },
            format="json",
        )
        assert competing_tutor_req.status_code == status.HTTP_201_CREATED
        competing_tutor_req_id = competing_tutor_req.json()["id"]

        # 5. Student 3 submits a BACK-TO-BACK non-overlapping request [15:00, 16:00) -> kept!
        student3 = _make_user("req_s3@mmu.edu.my")
        s3_client = _auth_client(student3)
        adjacent_req = s3_client.post(
            "/api/tutoring/requests/",
            {
                "subject_id": subject.pk,
                "learning_need": "Adjacent back-to-back slot",
                "tutor_id": tutor1.pk,
                "requested_start_at": slot2_start.isoformat(),
                "requested_end_at": slot2_end.isoformat(),
            },
            format="json",
        )
        assert adjacent_req.status_code == status.HTTP_201_CREATED
        adjacent_req_id = adjacent_req.json()["id"]

        # Overlapping PENDING request for Student 1 with Tutor 2 (simulating concurrency)
        competing_student_req = TutoringRequest.objects.create(
            student=student1,
            tutor=tutor2,
            subject=subject,
            learning_need="Student overlapping pending with Tutor 2",
            requested_start_at=slot1_start,
            requested_end_at=slot1_end,
            status=TutoringRequest.Status.PENDING,
        )

        # 6. Verify FR-19 weak-topic enrichment on tutor's incoming request list
        fake_weak = [
            {
                "topic_id": topic1.pk,
                "topic_name": topic1.name,
                "subject_id": subject.pk,
                "subject_code": subject.code,
                "accuracy": 40.0,
                "classification": "WEAK",
            }
        ]
        monkeypatch.setattr(
            "apps.diagnostics.selectors.get_students_weak_topics_batch",
            lambda pairs: {
                (sid, sub_id): fake_weak if sid == student1.pk else []
                for sid, sub_id in pairs
            },
        )
        incoming_res = t1_client.get(
            "/api/tutoring/requests/",
            {"mode": "tutor", "status": "PENDING", "subject_id": subject.pk},
        )
        assert incoming_res.status_code == status.HTTP_200_OK
        by_id = {item["id"]: item for item in incoming_res.json()["results"]}
        assert by_id[req1_id]["student_weak_topics"] == fake_weak
        assert by_id[competing_tutor_req_id]["student_weak_topics"] == []

        # Student mode returns None for student_weak_topics
        student_list_res = s1_client.get("/api/tutoring/requests/", {"mode": "student"})
        assert student_list_res.status_code == status.HTTP_200_OK
        assert student_list_res.json()["results"][0]["student_weak_topics"] is None

        # 7. Tutor 2 cannot accept Tutor 1's request -> 403
        assert _auth_client(tutor2_user).post(
            f"/api/tutoring/requests/{req1_id}/accept/"
        ).status_code == status.HTTP_403_FORBIDDEN

        # 8. Tutor 1 accepts req1 -> creates SCHEDULED session & auto-expires BOTH overlaps
        accept_res = t1_client.post(f"/api/tutoring/requests/{req1_id}/accept/")
        assert accept_res.status_code == status.HTTP_200_OK
        accept_data = accept_res.json()
        assert accept_data["request"]["status"] == TutoringRequest.Status.ACCEPTED
        assert accept_data["session"]["status"] == TutoringSession.Status.SCHEDULED
        assert accept_data["session"]["request_id"] == req1_id
        assert accept_data["expired_request_count"] == 2

        competing_tutor_obj = TutoringRequest.objects.get(pk=competing_tutor_req_id)
        assert competing_tutor_obj.status == TutoringRequest.Status.EXPIRED
        assert competing_tutor_obj.decision_reason == "Overlapping time slot was confirmed."

        competing_student_req.refresh_from_db()
        assert competing_student_req.status == TutoringRequest.Status.EXPIRED
        assert competing_student_req.decision_reason == "Overlapping time slot was confirmed."

        # Back-to-back [15:00, 16:00) stays PENDING and can still be accepted!
        adjacent_obj = TutoringRequest.objects.get(pk=adjacent_req_id)
        assert adjacent_obj.status == TutoringRequest.Status.PENDING
        accept_adj = t1_client.post(f"/api/tutoring/requests/{adjacent_req_id}/accept/")
        assert accept_adj.status_code == status.HTTP_200_OK
        assert accept_adj.json()["session"]["status"] == TutoringSession.Status.SCHEDULED

    def test_accept_hits_real_pg19_gist_exclusion_and_rolls_back(self):
        student1 = _make_user("gist_s1@mmu.edu.my")
        student2 = _make_user("gist_s2@mmu.edu.my")
        tutor1_user, tutor1 = _make_approved_tutor("gist_t1@mmu.edu.my")
        tutor2_user, tutor2 = _make_approved_tutor("gist_t2@mmu.edu.my")
        subject, _, _ = _make_subject_and_topics()
        _approve_offering(tutor1, subject)
        _approve_offering(tutor2, subject)

        for t in (tutor1, tutor2):
            TutorAvailability.objects.create(
                tutor=t,
                day_of_week=DayOfWeek.WEDNESDAY,
                start_time=time(13, 0),
                end_time=time(17, 0),
                is_active=True,
            )

        future_wed = _future_monday() + timedelta(days=2)
        start = datetime.combine(future_wed, time(14, 0), tzinfo=KL_TZ)
        end = datetime.combine(future_wed, time(15, 0), tzinfo=KL_TZ)

        # Existing SCHEDULED session for student1 + tutor1 at [14:00, 15:00)
        _create_direct_session(
            student=student1,
            tutor=tutor1,
            subject=subject,
            start_at=start,
            end_at=end,
        )

        # Tutor overlap PENDING request (student2 + tutor1 at [14:30, 15:30))
        tutor_conflict_req = TutoringRequest.objects.create(
            student=student2,
            tutor=tutor1,
            subject=subject,
            learning_need="Will collide on tutor GiST constraint",
            requested_start_at=start + timedelta(minutes=30),
            requested_end_at=end + timedelta(minutes=30),
            status=TutoringRequest.Status.PENDING,
        )
        res_tutor_gist = _auth_client(tutor1_user).post(
            f"/api/tutoring/requests/{tutor_conflict_req.pk}/accept/"
        )
        assert res_tutor_gist.status_code == status.HTTP_409_CONFLICT
        assert res_tutor_gist.json()["code"] == "SCHEDULING_CONFLICT"
        assert res_tutor_gist.json()["errors"]["constraint"] == "excl_tutor_scheduled_overlap"
        # Rolled back to PENDING!
        tutor_conflict_req.refresh_from_db()
        assert tutor_conflict_req.status == TutoringRequest.Status.PENDING

        # Student overlap PENDING request (student1 + tutor2 at [14:30, 15:30))
        student_conflict_req = TutoringRequest.objects.create(
            student=student1,
            tutor=tutor2,
            subject=subject,
            learning_need="Will collide on student GiST constraint",
            requested_start_at=start + timedelta(minutes=30),
            requested_end_at=end + timedelta(minutes=30),
            status=TutoringRequest.Status.PENDING,
        )
        res_student_gist = _auth_client(tutor2_user).post(
            f"/api/tutoring/requests/{student_conflict_req.pk}/accept/"
        )
        assert res_student_gist.status_code == status.HTTP_409_CONFLICT
        assert res_student_gist.json()["code"] == "SCHEDULING_CONFLICT"
        assert res_student_gist.json()["errors"]["constraint"] == "excl_student_scheduled_overlap"
        student_conflict_req.refresh_from_db()
        assert student_conflict_req.status == TutoringRequest.Status.PENDING

    def test_targeted_booking_validations_decline_and_cancel(self):
        student = _make_user("val_s@mmu.edu.my")
        tutor_user, tutor = _make_approved_tutor("val_t@mmu.edu.my", max_weekly_hours=1)
        subject1, topic1, _ = _make_subject_and_topics(code="CDS2214", title="Database Systems")
        subject2, other_topic, _ = _make_subject_and_topics(code="MAT2013", title="Discrete Math")
        _approve_offering(tutor, subject1)
        # subject2 offering is PENDING (not approved)
        _approve_offering(
            tutor,
            subject2,
            approval_status=TutorSubjectOffering.ApprovalStatus.PENDING,
        )

        TutorAvailability.objects.create(
            tutor=tutor,
            day_of_week=DayOfWeek.THURSDAY,
            start_time=time(14, 0),
            end_time=time(16, 0),
            is_active=True,
        )

        future_thu = _future_monday() + timedelta(days=3)
        slot_start = datetime.combine(future_thu, time(14, 0), tzinfo=KL_TZ)
        slot_end = datetime.combine(future_thu, time(15, 0), tzinfo=KL_TZ)

        s_client = _auth_client(student)
        t_client = _auth_client(tutor_user)

        # Self-booking rejected -> 400
        assert t_client.post(
            "/api/tutoring/requests/",
            {
                "subject_id": subject1.pk,
                "learning_need": "Self book",
                "tutor_id": tutor.pk,
                "requested_start_at": slot_start.isoformat(),
                "requested_end_at": slot_end.isoformat(),
            },
            format="json",
        ).status_code == status.HTTP_400_BAD_REQUEST

        # Topic mismatch -> 400
        assert s_client.post(
            "/api/tutoring/requests/",
            {
                "subject_id": subject1.pk,
                "topic_id": other_topic.pk,
                "learning_need": "Wrong topic",
            },
            format="json",
        ).status_code == status.HTTP_400_BAD_REQUEST

        # Partial targeting fields -> 400
        assert s_client.post(
            "/api/tutoring/requests/",
            {
                "subject_id": subject1.pk,
                "learning_need": "Partial fields",
                "tutor_id": tutor.pk,
            },
            format="json",
        ).status_code == status.HTTP_400_BAD_REQUEST

        # Unapproved subject offering -> 400
        assert s_client.post(
            "/api/tutoring/requests/",
            {
                "subject_id": subject2.pk,
                "learning_need": "Unapproved offering",
                "tutor_id": tutor.pk,
                "requested_start_at": slot_start.isoformat(),
                "requested_end_at": slot_end.isoformat(),
            },
            format="json",
        ).status_code == status.HTTP_400_BAD_REQUEST

        # Past time -> 400
        past_start = timezone.now() - timedelta(hours=2)
        past_end = timezone.now() - timedelta(hours=1)
        assert s_client.post(
            "/api/tutoring/requests/",
            {
                "subject_id": subject1.pk,
                "learning_need": "Past slot",
                "tutor_id": tutor.pk,
                "requested_start_at": past_start.isoformat(),
                "requested_end_at": past_end.isoformat(),
            },
            format="json",
        ).status_code == status.HTTP_400_BAD_REQUEST

        # Outside tutor availability -> 409
        assert s_client.post(
            "/api/tutoring/requests/",
            {
                "subject_id": subject1.pk,
                "learning_need": "Outside availability",
                "tutor_id": tutor.pk,
                "requested_start_at": datetime.combine(
                    future_thu, time(10, 0), tzinfo=KL_TZ
                ).isoformat(),
                "requested_end_at": datetime.combine(
                    future_thu, time(11, 0), tzinfo=KL_TZ
                ).isoformat(),
            },
            format="json",
        ).status_code == status.HTTP_409_CONFLICT

        # Exceeds max_weekly_hours=1 (requesting 2 hours) -> 409
        assert s_client.post(
            "/api/tutoring/requests/",
            {
                "subject_id": subject1.pk,
                "learning_need": "Too long for capacity",
                "tutor_id": tutor.pk,
                "requested_start_at": slot_start.isoformat(),
                "requested_end_at": (slot_start + timedelta(hours=2)).isoformat(),
            },
            format="json",
        ).status_code == status.HTTP_409_CONFLICT

        # Valid 1-hour targeted booking succeeds -> then Tutor declines with reason
        ok_req = s_client.post(
            "/api/tutoring/requests/",
            {
                "subject_id": subject1.pk,
                "topic_id": topic1.pk,
                "learning_need": "Valid targeted booking",
                "tutor_id": tutor.pk,
                "requested_start_at": slot_start.isoformat(),
                "requested_end_at": slot_end.isoformat(),
            },
            format="json",
        )
        assert ok_req.status_code == status.HTTP_201_CREATED
        req_id = ok_req.json()["id"]

        # Duplicate overlapping PENDING request by same student -> 409
        assert s_client.post(
            "/api/tutoring/requests/",
            {
                "subject_id": subject1.pk,
                "learning_need": "Duplicate overlap",
                "tutor_id": tutor.pk,
                "requested_start_at": slot_start.isoformat(),
                "requested_end_at": slot_end.isoformat(),
            },
            format="json",
        ).status_code == status.HTTP_409_CONFLICT

        decline_res = t_client.post(
            f"/api/tutoring/requests/{req_id}/decline/",
            {"reason": "Attending department seminar."},
            format="json",
        )
        assert decline_res.status_code == status.HTTP_200_OK
        assert decline_res.json()["status"] == TutoringRequest.Status.DECLINED
        assert decline_res.json()["decision_reason"] == "Attending department seminar."

        # Cannot cancel an already DECLINED request -> 409
        assert s_client.post(
            f"/api/tutoring/requests/{req_id}/cancel/"
        ).status_code == status.HTTP_409_CONFLICT

        # Student creates another OPEN request and cancels it cleanly
        open_req = s_client.post(
            "/api/tutoring/requests/",
            {"subject_id": subject1.pk, "learning_need": "Temporary help"},
            format="json",
        )
        assert open_req.status_code == status.HTTP_201_CREATED
        cancel_res = s_client.post(
            f"/api/tutoring/requests/{open_req.json()['id']}/cancel/",
            {"reason": "Resolved on my own."},
            format="json",
        )
        assert cancel_res.status_code == status.HTTP_200_OK
        assert cancel_res.json()["status"] == TutoringRequest.Status.CANCELLED
        assert cancel_res.json()["decision_reason"] == "Resolved on my own."

    def test_accept_rechecks_past_slot_and_paused_availability(self):
        student = _make_user("recheck_s@mmu.edu.my")
        tutor_user, tutor = _make_approved_tutor("recheck_t@mmu.edu.my")
        subject, _, _ = _make_subject_and_topics()
        _approve_offering(tutor, subject)

        avail = TutorAvailability.objects.create(
            tutor=tutor,
            day_of_week=DayOfWeek.FRIDAY,
            start_time=time(10, 0),
            end_time=time(12, 0),
            is_active=True,
        )

        # Past pending request cannot be accepted -> 409
        past_req = TutoringRequest.objects.create(
            student=student,
            tutor=tutor,
            subject=subject,
            learning_need="Past request",
            requested_start_at=timezone.now() - timedelta(hours=2),
            requested_end_at=timezone.now() - timedelta(hours=1),
            status=TutoringRequest.Status.PENDING,
        )
        t_client = _auth_client(tutor_user)
        past_accept = t_client.post(f"/api/tutoring/requests/{past_req.pk}/accept/")
        assert past_accept.status_code == status.HTTP_409_CONFLICT
        assert past_accept.json()["code"] == "SLOT_EXPIRED"

        # Future pending request fails if tutor paused availability before accepting -> 409
        future_fri = _future_monday() + timedelta(days=4)
        fut_req = TutoringRequest.objects.create(
            student=student,
            tutor=tutor,
            subject=subject,
            learning_need="Future request",
            requested_start_at=datetime.combine(future_fri, time(10, 0), tzinfo=KL_TZ),
            requested_end_at=datetime.combine(future_fri, time(11, 0), tzinfo=KL_TZ),
            status=TutoringRequest.Status.PENDING,
        )
        avail.is_active = False
        avail.save(update_fields=["is_active"])

        paused_accept = t_client.post(f"/api/tutoring/requests/{fut_req.pk}/accept/")
        assert paused_accept.status_code == status.HTTP_409_CONFLICT
        assert paused_accept.json()["code"] == "SCHEDULING_CONFLICT"


# ---------------------------------------------------------------------------
# 5. Sessions Listing, Detail, Participant Cancel & Coordinator Override (UC-27)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestSessionsAndCoordinatorOverride:
    def test_sessions_list_detail_filters_and_weak_topics_on_tutor_view(self, monkeypatch):
        student = _make_user("sess_s@mmu.edu.my", full_name="Session Student")
        other_student = _make_user("sess_other@mmu.edu.my")
        tutor_user, tutor = _make_approved_tutor("sess_t@mmu.edu.my", full_name="Session Tutor")
        coord = _make_user("sess_coord@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        subject, topic1, _ = _make_subject_and_topics()

        future_mon = _future_monday()
        upcoming = _create_direct_session(
            student=student,
            tutor=tutor,
            subject=subject,
            topic=topic1,
            start_at=datetime.combine(future_mon, time(14, 0), tzinfo=KL_TZ),
            end_at=datetime.combine(future_mon, time(15, 0), tzinfo=KL_TZ),
            session_status=TutoringSession.Status.SCHEDULED,
        )
        completed = _create_direct_session(
            student=student,
            tutor=tutor,
            subject=subject,
            topic=topic1,
            start_at=timezone.now() - timedelta(days=2),
            end_at=timezone.now() - timedelta(days=2) + timedelta(hours=1),
            session_status=TutoringSession.Status.COMPLETED,
        )
        Attendance.objects.create(
            session=completed,
            attendance_status=Attendance.AttendanceStatus.PRESENT,
            tutor_present=True,
            actual_duration_minutes=60,
            marked_by=tutor_user,
        )
        TutorEvaluation.objects.create(
            session=completed,
            rating=5,
            clarity_rating=4,
            feedback="Great explanation!",
        )

        fake_weak = [
            {
                "topic_id": topic1.pk,
                "topic_name": topic1.name,
                "subject_id": subject.pk,
                "subject_code": subject.code,
                "accuracy": 50.0,
                "classification": "WEAK",
            }
        ]
        monkeypatch.setattr(
            "apps.diagnostics.selectors.get_students_weak_topics_batch",
            lambda pairs: {pair: fake_weak for pair in pairs},
        )

        # Tutor list & detail include student_weak_topics, attendance, evaluation
        t_client = _auth_client(tutor_user)
        t_list = t_client.get(
            "/api/sessions/",
            {
                "mode": "tutor",
                "status": "COMPLETED",
                "subject_id": subject.pk,
            },
        )
        assert t_list.status_code == status.HTTP_200_OK
        items = t_list.json()["results"]
        assert len(items) == 1
        assert items[0]["id"] == completed.pk
        assert items[0]["student_weak_topics"] == fake_weak
        assert items[0]["attendance"]["attendance_status"] == "PRESENT"
        assert items[0]["evaluation"]["rating"] == 5

        t_detail = t_client.get(f"/api/sessions/{upcoming.pk}/")
        assert t_detail.status_code == status.HTTP_200_OK
        assert t_detail.json()["student_weak_topics"] == fake_weak

        # Student detail does NOT include student_weak_topics
        s_detail = _auth_client(student).get(f"/api/sessions/{upcoming.pk}/")
        assert s_detail.status_code == status.HTTP_200_OK
        assert s_detail.json()["student_weak_topics"] is None

        # Unrelated student gets 403 on detail & coordinator mode
        other_client = _auth_client(other_student)
        assert other_client.get(f"/api/sessions/{upcoming.pk}/").status_code == (
            status.HTTP_403_FORBIDDEN
        )
        assert other_client.get("/api/sessions/", {"mode": "coordinator"}).status_code == (
            status.HTTP_403_FORBIDDEN
        )
        assert other_client.get("/api/sessions/", {"mode": "tutor"}).status_code == (
            status.HTTP_403_FORBIDDEN
        )

        # Coordinator filters by date_from / date_to
        c_client = _auth_client(coord)
        c_filtered = c_client.get(
            "/api/sessions/",
            {
                "mode": "coordinator",
                "date_from": future_mon.isoformat(),
                "date_to": future_mon.isoformat(),
            },
        )
        assert c_filtered.status_code == status.HTTP_200_OK
        assert [s["id"] for s in c_filtered.json()["results"]] == [upcoming.pk]

        # Inverted date range -> 400
        assert c_client.get(
            "/api/sessions/",
            {
                "date_from": (future_mon + timedelta(days=2)).isoformat(),
                "date_to": future_mon.isoformat(),
            },
        ).status_code == status.HTTP_400_BAD_REQUEST

    def test_participant_cancel_and_past_session_guard(self):
        student = _make_user("cancel_s@mmu.edu.my")
        other = _make_user("cancel_other@mmu.edu.my")
        tutor_user, tutor = _make_approved_tutor("cancel_t@mmu.edu.my")
        subject, _, _ = _make_subject_and_topics()

        future_mon = _future_monday()
        s_future = _create_direct_session(
            student=student,
            tutor=tutor,
            subject=subject,
            start_at=datetime.combine(future_mon, time(14, 0), tzinfo=KL_TZ),
            end_at=datetime.combine(future_mon, time(15, 0), tzinfo=KL_TZ),
        )
        s_past = _create_direct_session(
            student=student,
            tutor=tutor,
            subject=subject,
            start_at=timezone.now() - timedelta(hours=1),
            end_at=timezone.now() + timedelta(minutes=30),
        )

        # Unrelated student cannot cancel -> 403
        assert _auth_client(other).post(
            f"/api/sessions/{s_future.pk}/cancel/",
            {"reason": "No access"},
            format="json",
        ).status_code == status.HTTP_403_FORBIDDEN

        # Past/started session cannot be cancelled -> 409 directing tutor to UC-21 attendance
        past_res = _auth_client(tutor_user).post(
            f"/api/sessions/{s_past.pk}/cancel/",
            {"reason": "Too late"},
            format="json",
        )
        assert past_res.status_code == status.HTTP_409_CONFLICT
        assert "UC-21" in past_res.json()["detail"]
        assert "attendance" in past_res.json()["detail"].lower()

        # Student cancels future session without mandatory reason and without override audit log
        cancel_res = _auth_client(student).post(
            f"/api/sessions/{s_future.pk}/cancel/",
            {"cancel_reason": "Medical appointment"},
            format="json",
        )
        assert cancel_res.status_code == status.HTTP_200_OK
        assert cancel_res.json()["status"] == TutoringSession.Status.CANCELLED
        assert cancel_res.json()["cancelled_by_id"] == student.pk
        assert cancel_res.json()["cancel_reason"] == "Medical appointment"
        assert not AuditLog.objects.filter(
            action="SESSION_OVERRIDDEN",
            entity_id=str(s_future.pk),
        ).exists()

        # Re-cancelling an already cancelled session -> 409
        assert _auth_client(tutor_user).post(
            f"/api/sessions/{s_future.pk}/cancel/"
        ).status_code == status.HTTP_409_CONFLICT

    def test_coordinator_override_requires_reason_writes_audit_log_and_rolls_back_atomically(self):
        student = _make_user("ovr_s@mmu.edu.my")
        _, tutor = _make_approved_tutor("ovr_t@mmu.edu.my")
        coord = _make_user("ovr_coord@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        admin = _make_user("ovr_admin@mmu.edu.my", base_role=User.BaseRole.ADMIN)
        subject, _, _ = _make_subject_and_topics()

        future_mon = _future_monday()
        session1 = _create_direct_session(
            student=student,
            tutor=tutor,
            subject=subject,
            start_at=datetime.combine(future_mon, time(14, 0), tzinfo=KL_TZ),
            end_at=datetime.combine(future_mon, time(15, 0), tzinfo=KL_TZ),
        )
        session2 = _create_direct_session(
            student=student,
            tutor=tutor,
            subject=subject,
            start_at=datetime.combine(future_mon, time(16, 0), tzinfo=KL_TZ),
            end_at=datetime.combine(future_mon, time(17, 0), tzinfo=KL_TZ),
        )

        coord_client = _auth_client(coord)

        # Blank reason rejected with 400
        blank_res = coord_client.post(
            f"/api/sessions/{session1.pk}/cancel/",
            {"reason": "   "},
            format="json",
        )
        assert blank_res.status_code == status.HTTP_400_BAD_REQUEST
        assert blank_res.json()["code"] == "OVERRIDE_REASON_REQUIRED"

        # Atomic rollback when AuditLog.objects.create fails (UC-27)
        with (
            patch(
                "apps.accounts.models.AuditLog.objects.create",
                side_effect=DatabaseError("Simulated audit write failure"),
            ),
            pytest.raises(DatabaseError),
        ):
            coord_client.post(
                f"/api/sessions/{session1.pk}/cancel/",
                {"reason": "Emergency room maintenance"},
                format="json",
            )

        session1.refresh_from_db()
        assert session1.status == TutoringSession.Status.SCHEDULED
        assert session1.cancelled_by_id is None
        assert session1.cancel_reason == ""

        # Successful Coordinator override writes atomic AuditLog(action="SESSION_OVERRIDDEN")
        ok_override = coord_client.post(
            f"/api/sessions/{session1.pk}/cancel/",
            {"reason": "University holiday rescheduled"},
            format="json",
        )
        assert ok_override.status_code == status.HTTP_200_OK
        assert ok_override.json()["status"] == TutoringSession.Status.CANCELLED
        assert ok_override.json()["cancelled_by_id"] == coord.pk

        audit = AuditLog.objects.get(action="SESSION_OVERRIDDEN", entity_id=str(session1.pk))
        assert audit.user_id == coord.pk
        assert audit.entity_name == "TutoringSession"
        assert audit.metadata["before"]["status"] == "SCHEDULED"
        assert audit.metadata["after"]["status"] == "CANCELLED"
        assert audit.metadata["after"]["cancelled_by_id"] == coord.pk
        assert audit.metadata["reason"] == "University holiday rescheduled"

        # Admin override also works and records SESSION_OVERRIDDEN
        admin_override = _auth_client(admin).post(
            f"/api/sessions/{session2.pk}/cancel/",
            {"reason": "System admin schedule override", "override": True},
            format="json",
        )
        assert admin_override.status_code == status.HTTP_200_OK
        assert AuditLog.objects.filter(
            action="SESSION_OVERRIDDEN",
            entity_id=str(session2.pk),
            user=admin,
        ).exists()


# ---------------------------------------------------------------------------
# 6. N+1 Query Guard Tests (assertNumQueries)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestSchedulingQueryEfficiency:
    def test_slots_requests_and_sessions_have_no_n_plus_1_queries(
        self,
        django_assert_num_queries,
    ):
        tutor_user, tutor = _make_approved_tutor("perf_tutor@mmu.edu.my")
        coord = _make_user("perf_coord@mmu.edu.my", base_role=User.BaseRole.COORDINATOR)
        subject, topic1, _ = _make_subject_and_topics()
        _approve_offering(tutor, subject)

        for dow in (DayOfWeek.MONDAY, DayOfWeek.WEDNESDAY, DayOfWeek.FRIDAY):
            TutorAvailability.objects.create(
                tutor=tutor,
                day_of_week=dow,
                start_time=time(10, 0),
                end_time=time(16, 0),
                is_active=True,
            )

        future_mon = _future_monday()
        students = [_make_user(f"perf_s{i}@mmu.edu.my") for i in range(5)]

        # Create 5 incoming requests and 5 sessions with attendance & evaluation
        for i, st in enumerate(students):
            start_dt = datetime.combine(
                future_mon + timedelta(days=i),
                time(10, 0),
                tzinfo=KL_TZ,
            )
            TutoringRequest.objects.create(
                student=st,
                tutor=tutor,
                subject=subject,
                topic=topic1,
                learning_need=f"Need #{i}",
                requested_start_at=start_dt,
                requested_end_at=start_dt + timedelta(hours=1),
                status=TutoringRequest.Status.PENDING,
            )
            sess = _create_direct_session(
                student=st,
                tutor=tutor,
                subject=subject,
                topic=topic1,
                start_at=start_dt + timedelta(days=14),
                end_at=start_dt + timedelta(days=14, hours=1),
                session_status=TutoringSession.Status.COMPLETED,
            )
            Attendance.objects.create(
                session=sess,
                attendance_status=Attendance.AttendanceStatus.PRESENT,
                tutor_present=True,
                actual_duration_minutes=60,
                marked_by=tutor_user,
            )
            TutorEvaluation.objects.create(
                session=sess,
                rating=5,
                clarity_rating=5,
                feedback="Great!",
            )

        # 1. GET /api/scheduling/slots/ across 14 days: fixed 6 queries!
        student_client = _auth_client(students[0])
        with django_assert_num_queries(6):
            slots_res = student_client.get(
                "/api/scheduling/slots/",
                {
                    "tutor_id": tutor.pk,
                    "date_from": future_mon.isoformat(),
                    "date_to": (future_mon + timedelta(days=13)).isoformat(),
                    "duration_minutes": 60,
                },
            )
        assert slots_res.status_code == status.HTTP_200_OK
        assert len(slots_res.json()["slots"]) > 0

        # 2. GET /api/tutoring/requests/?mode=tutor with 5 unique students (no attempts yet):
        #    COUNT + SELECT + 1 batched DISTINCT ON weak-topics query = 3 constant queries!
        tutor_client = _auth_client(tutor_user)
        with django_assert_num_queries(3):
            req_res = tutor_client.get("/api/tutoring/requests/", {"mode": "tutor"})
        assert req_res.status_code == status.HTTP_200_OK
        assert len(req_res.json()["results"]) == 10

        # 3. GET /api/sessions/?mode=coordinator with 5 sessions (+attendance/eval): 2 queries!
        coord_client = _auth_client(coord)
        with django_assert_num_queries(2):
            sess_res = coord_client.get("/api/sessions/", {"mode": "coordinator"})
        assert sess_res.status_code == status.HTTP_200_OK
        assert len(sess_res.json()["results"]) == 5

        # 4. GET /api/sessions/?mode=tutor with 5 unique students (no attempts yet): 3 queries!
        with django_assert_num_queries(3):
            tutor_sess_res = tutor_client.get("/api/sessions/", {"mode": "tutor"})
        assert tutor_sess_res.status_code == status.HTTP_200_OK
        assert len(tutor_sess_res.json()["results"]) == 5

        # 5. Seed real quiz attempts for ALL 5 students -> still constant 4 queries (strict O(1))!
        quiz = DiagnosticQuiz.objects.create(
            subject=subject,
            created_by=coord,
            published_by=coord,
            title="Scheduling Perf Quiz",
            status=DiagnosticQuiz.Status.PUBLISHED,
            published_at=timezone.now(),
        )
        question = QuizQuestion.objects.create(
            quiz=quiz,
            topic=topic1,
            position=1,
            question_text="Perf Q1?",
        )
        wrong_opt = QuizOption.objects.create(
            question=question,
            position=1,
            option_text="Wrong",
            is_correct=False,
        )
        QuizOption.objects.create(
            question=question,
            position=2,
            option_text="Right",
            is_correct=True,
        )
        for st in students:
            att = QuizAttempt.objects.create(quiz=quiz, student=st, score=0)
            QuizAnswer.objects.create(
                attempt=att,
                question=question,
                option=wrong_opt,
                is_correct=False,
            )

        # COUNT + SELECT + batched DISTINCT ON + batched QuizAnswer GROUP BY = 4 constant queries
        with django_assert_num_queries(4):
            req_with_diag = tutor_client.get("/api/tutoring/requests/", {"mode": "tutor"})
        assert req_with_diag.status_code == status.HTTP_200_OK
        assert all(
            len(item["student_weak_topics"]) == 1
            and item["student_weak_topics"][0]["classification"] == "WEAK"
            for item in req_with_diag.json()["results"]
        )

        with django_assert_num_queries(4):
            sess_with_diag = tutor_client.get("/api/sessions/", {"mode": "tutor"})
        assert sess_with_diag.status_code == status.HTTP_200_OK
        assert all(
            len(item["student_weak_topics"]) == 1
            and item["student_weak_topics"][0]["classification"] == "WEAK"
            for item in sess_with_diag.json()["results"]
        )

    def test_batched_scheduling_selectors_match_single_and_isolate_tutors(
        self,
        django_assert_num_queries,
    ):
        tutor1_user, tutor1 = _make_approved_tutor("batch_t1@mmu.edu.my", max_weekly_hours=10)
        tutor2_user, tutor2 = _make_approved_tutor("batch_t2@mmu.edu.my", max_weekly_hours=10)
        student = _make_user("batch_student@mmu.edu.my")
        other_student = _make_user("batch_other@mmu.edu.my")
        subject, topic1, _ = _make_subject_and_topics(code="BAT2104")

        for tutor in (tutor1, tutor2):
            TutorAvailability.objects.create(
                tutor=tutor,
                day_of_week=DayOfWeek.MONDAY,
                start_time=time(10, 0),
                end_time=time(14, 0),
                is_active=True,
            )

        future_mon = _future_monday()
        # Tutor 1 has a class block at 11:00-12:00 and a scheduled session at 12:00-13:00.
        # Tutor 2 has neither, so Tutor 1's blockers MUST NOT leak onto Tutor 2!
        WeeklyClassBlock.objects.create(
            user=tutor1_user,
            day_of_week=DayOfWeek.MONDAY,
            start_time=time(11, 0),
            end_time=time(12, 0),
            label="Tutor 1 Lecture",
        )
        _create_direct_session(
            student=other_student,
            tutor=tutor1,
            subject=subject,
            topic=topic1,
            start_at=datetime.combine(future_mon, time(12, 0), tzinfo=KL_TZ),
            end_at=datetime.combine(future_mon, time(13, 0), tzinfo=KL_TZ),
            session_status=TutoringSession.Status.SCHEDULED,
        )
        # Student has a class block at 10:00-11:00 -> blocks BOTH tutors
        WeeklyClassBlock.objects.create(
            user=student,
            day_of_week=DayOfWeek.MONDAY,
            start_time=time(10, 0),
            end_time=time(11, 0),
            label="Student Lecture",
        )

        # Batched booked hours: 1 query for both tutors
        with django_assert_num_queries(1):
            hours_map = get_tutors_weekly_booked_hours_batch(
                [tutor1.pk, tutor2.pk],
                future_mon,
            )
        assert hours_map == {tutor1.pk: 1.0, tutor2.pk: 0.0}
        assert hours_map[tutor1.pk] == get_tutor_weekly_booked_hours(tutor1.pk, future_mon)
        assert hours_map[tutor2.pk] == get_tutor_weekly_booked_hours(tutor2.pk, future_mon)

        # Batched slots: fixed 6 queries for BOTH tutors combined
        with django_assert_num_queries(6):
            slots_map = compute_available_slots_batch(
                tutor_ids=[tutor1.pk, tutor2.pk],
                student_id=student.pk,
                date_from=future_mon,
                date_to=future_mon,
                duration_minutes=60,
            )

        assert slots_map[tutor1.pk] == compute_available_slots(
            tutor_id=tutor1.pk,
            student_id=student.pk,
            date_from=future_mon,
            date_to=future_mon,
            duration_minutes=60,
        )
        assert slots_map[tutor2.pk] == compute_available_slots(
            tutor_id=tutor2.pk,
            student_id=student.pk,
            date_from=future_mon,
            date_to=future_mon,
            duration_minutes=60,
        )
        # Tutor 1 only free 13:00-14:00 (1 slot); Tutor 2 free 11:00-14:00 (3 slots)
        assert len(slots_map[tutor1.pk]) == 1
        assert len(slots_map[tutor2.pk]) == 3
