"""Full unmocked cross-module E2E, RBAC matrix, GiST override, and seeded-data integration tests."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from django.core.management import call_command
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from apps.accounts.models import AcademicProfile, AuditLog, User
from apps.catalog.models import Subject, Topic, TutorProfile, TutorSubjectOffering
from apps.scheduling.models import (
    TutorAvailability,
    TutoringRequest,
    TutoringSession,
)

KL_TZ = ZoneInfo("Asia/Kuala_Lumpur")
TEST_PASSWORD = "UniPeerStrong123!"
DEMO_PASSWORD = "UniPeer123!"


def _future_weekday(days_ahead: int = 3) -> date:
    """Return a future date in Asia/Kuala_Lumpur safely ahead of now."""
    return timezone.localdate() + timedelta(days=days_ahead)


def _auth_client(user: User) -> APIClient:
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _csrf_login(email: str, password: str) -> tuple[APIClient, str]:
    """Authenticate an APIClient with full CSRF + Session cookie enforcement."""
    client = APIClient(enforce_csrf_checks=True)
    csrf_res = client.get("/api/auth/csrf/")
    assert csrf_res.status_code == status.HTTP_200_OK
    token = csrf_res.json()["csrfToken"]

    login_res = client.post(
        "/api/auth/login/",
        {"email": email, "password": password},
        format="json",
        HTTP_X_CSRFTOKEN=token,
    )
    assert login_res.status_code == status.HTTP_200_OK, login_res.content
    rotated_token = client.cookies["csrftoken"].value
    return client, rotated_token


# ---------------------------------------------------------------------------
# 1. Full Unmocked Cross-Module Lifecycle E2E
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestFullUniPeerLifecycleE2E:
    def test_complete_cross_module_workflow_without_mocks(self):
        """Exercise all 5 modules end-to-end with zero mocks or monkeypatches."""
        admin_user = User.objects.create_user(
            email="e2e.admin@mmu.edu.my",
            password=TEST_PASSWORD,
            full_name="Dr. E2E Admin",
            base_role=User.BaseRole.ADMIN,
            is_staff=True,
        )
        coordinator = User.objects.create_user(
            email="e2e.coord@mmu.edu.my",
            password=TEST_PASSWORD,
            full_name="Prof. E2E Coordinator",
            base_role=User.BaseRole.COORDINATOR,
        )

        # Target booking day 3 days in the future (KL timezone)
        target_day = _future_weekday(days_ahead=3)
        target_dow = target_day.weekday()

        # ------------------------------------------------------------------
        # Step 1: Student registers (with CSRF) -> logs in -> updates profile & class block
        # ------------------------------------------------------------------
        student_client = APIClient(enforce_csrf_checks=True)
        csrf_token = student_client.get("/api/auth/csrf/").json()["csrfToken"]

        reg_res = student_client.post(
            "/api/auth/register/",
            {
                "email": "e2e.student@mmu.edu.my",
                "password": TEST_PASSWORD,
                "full_name": "E2E Learner Initial",
            },
            format="json",
            HTTP_X_CSRFTOKEN=csrf_token,
        )
        assert reg_res.status_code == status.HTTP_201_CREATED
        student_id = reg_res.json()["user"]["id"]

        login_res = student_client.post(
            "/api/auth/login/",
            {"email": "e2e.student@mmu.edu.my", "password": TEST_PASSWORD},
            format="json",
            HTTP_X_CSRFTOKEN=csrf_token,
        )
        assert login_res.status_code == status.HTTP_200_OK
        student_csrf = student_client.cookies["csrftoken"].value

        prof_res = student_client.patch(
            "/api/profile/",
            {
                "full_name": "Siti Nurhaliza Learner",
                "academic_profile": {
                    "student_id_no": "1231199001",
                    "program": "B.Sc. Software Engineering",
                    "year_of_study": 2,
                    "cgpa": "3.42",
                },
            },
            format="json",
            HTTP_X_CSRFTOKEN=student_csrf,
        )
        assert prof_res.status_code == status.HTTP_200_OK
        assert prof_res.json()["full_name"] == "Siti Nurhaliza Learner"
        assert prof_res.json()["academic_profile"]["cgpa"] == "3.42"

        # Student has a recurring class [14:00, 15:00) on target_dow -> carves tutor's 14-17 window
        block_res = student_client.post(
            "/api/timetable/blocks/",
            {
                "day_of_week": target_dow,
                "start_time": "14:00:00",
                "end_time": "15:00:00",
                "label": "Operating Systems Lecture",
            },
            format="json",
            HTTP_X_CSRFTOKEN=student_csrf,
        )
        assert block_res.status_code == status.HTTP_201_CREATED

        # ------------------------------------------------------------------
        # Step 2: Coordinator creates Subject + Topics + authors & publishes DiagnosticQuiz
        # ------------------------------------------------------------------
        coord_client = _auth_client(coordinator)

        subj_res = coord_client.post(
            "/api/catalog/subjects/",
            {
                "code": "csc9101",
                "title": "Algorithm Design & Analysis",
                "department": "Faculty of Computing and Informatics",
            },
            format="json",
        )
        assert subj_res.status_code == status.HTTP_201_CREATED
        subject_id = subj_res.json()["id"]
        assert subj_res.json()["code"] == "CSC9101"

        dp_topic_res = coord_client.post(
            f"/api/catalog/subjects/{subject_id}/topics/",
            {"name": "Dynamic Programming", "difficulty": "HARD"},
            format="json",
        )
        assert dp_topic_res.status_code == status.HTTP_201_CREATED
        dp_topic_id = dp_topic_res.json()["id"]

        rec_topic_res = coord_client.post(
            f"/api/catalog/subjects/{subject_id}/topics/",
            {"name": "Recursion Basics", "difficulty": "EASY"},
            format="json",
        )
        assert rec_topic_res.status_code == status.HTTP_201_CREATED
        rec_topic_id = rec_topic_res.json()["id"]

        quiz_res = coord_client.post(
            "/api/coordinator/quizzes/",
            {
                "subject_id": subject_id,
                "title": "CSC9101 Readiness Diagnostic",
                "questions": [
                    {
                        "topic_id": dp_topic_id,
                        "difficulty": "HARD",
                        "position": 1,
                        "question_text": "Which property enables Dynamic Programming?",
                        "options": [
                            {
                                "position": 1,
                                "option_text": "Overlapping subproblems",
                                "is_correct": True,
                            },
                            {"position": 2, "option_text": "Random pivoting", "is_correct": False},
                            {"position": 3, "option_text": "Greedy swap only", "is_correct": False},
                        ],
                    },
                    {
                        "topic_id": dp_topic_id,
                        "difficulty": "HARD",
                        "position": 2,
                        "question_text": "Top-down DP caches subproblem answers via what?",
                        "options": [
                            {"position": 1, "option_text": "Memoization", "is_correct": True},
                            {"position": 2, "option_text": "Hashing salts", "is_correct": False},
                        ],
                    },
                    {
                        "topic_id": rec_topic_id,
                        "difficulty": "EASY",
                        "position": 3,
                        "question_text": "What prevents infinite recursion?",
                        "options": [
                            {"position": 1, "option_text": "Base case", "is_correct": True},
                            {"position": 2, "option_text": "Global variable", "is_correct": False},
                        ],
                    },
                ],
            },
            format="json",
        )
        assert quiz_res.status_code == status.HTTP_201_CREATED
        quiz_id = quiz_res.json()["id"]

        pub_res = coord_client.post(f"/api/coordinator/quizzes/{quiz_id}/publish/")
        assert pub_res.status_code == status.HTTP_200_OK
        assert pub_res.json()["status"] == "PUBLISHED"

        # ------------------------------------------------------------------
        # Step 3: Student takes quiz -> real weak topic flagged -> /api/auth/me/ badge updated
        # ------------------------------------------------------------------
        runner_res = student_client.get(f"/api/diagnostics/quizzes/{quiz_id}/")
        assert runner_res.status_code == status.HTTP_200_OK
        runner_questions = runner_res.json()["questions"]
        assert len(runner_questions) == 3
        for q in runner_questions:
            for opt in q["options"]:
                assert "is_correct" not in opt

        # Answer Q1 & Q2 (Dynamic Programming) WRONG (pos 2), Q3 (Recursion) RIGHT (pos 1)
        answers_payload = []
        for q in runner_questions:
            if q["topic_id"] == dp_topic_id:
                chosen = next(opt for opt in q["options"] if opt["position"] == 2)
            else:
                chosen = next(opt for opt in q["options"] if opt["position"] == 1)
            answers_payload.append({"question_id": q["id"], "option_id": chosen["id"]})

        submit_res = student_client.post(
            f"/api/diagnostics/quizzes/{quiz_id}/submit/",
            {"answers": answers_payload},
            format="json",
            HTTP_X_CSRFTOKEN=student_csrf,
        )
        assert submit_res.status_code == status.HTTP_201_CREATED
        submit_data = submit_res.json()
        assert Decimal(str(submit_data["score"])) == Decimal("33.33")
        breakdown_by_topic = {row["topic_id"]: row for row in submit_data["topic_breakdown"]}
        assert breakdown_by_topic[dp_topic_id]["status"] == "WEAK"
        assert breakdown_by_topic[dp_topic_id]["accuracy"] == 0.0
        assert breakdown_by_topic[rec_topic_id]["status"] == "STRONG"

        # Verify /api/auth/me/ returns live dashboard_badges.weak_topics == 1
        me_after_quiz = student_client.get("/api/auth/me/")
        assert me_after_quiz.status_code == status.HTTP_200_OK
        assert me_after_quiz.json()["dashboard_badges"]["weak_topics"] == 1

        # ------------------------------------------------------------------
        # Step 4: Peer Tutor applies -> Coordinator approves -> Tutor adds active availability
        # ------------------------------------------------------------------
        tutor_user = User.objects.create_user(
            email="e2e.tutor@mmu.edu.my",
            password=TEST_PASSWORD,
            full_name="Hafiz Peer Tutor",
            base_role=User.BaseRole.STUDENT,
            tutor_status=User.TutorStatus.NONE,
        )
        AcademicProfile.objects.create(
            user=tutor_user,
            student_id_no="1211199002",
            program="B.Sc. Computer Science",
            year_of_study=3,
            cgpa=Decimal("3.92"),
        )
        tutor_client = _auth_client(tutor_user)

        apply_res = tutor_client.post(
            "/api/tutors/apply/",
            {
                "bio": "Competitive programmer specializing in DP and graphs.",
                "statement": "I want to help peers gain confidence in algorithms.",
                "max_weekly_hours": 10,
                "offerings": [{"subject_id": subject_id, "achieved_grade": "A+"}],
            },
            format="json",
        )
        assert apply_res.status_code == status.HTTP_201_CREATED
        assert apply_res.json()["tutor_status"] == "PENDING"

        review_res = coord_client.patch(
            f"/api/coordinator/tutors/{tutor_user.pk}/review/",
            {
                "action": "APPROVE",
                "approve_all_pending_offerings": True,
                "reason": "Strong A+ transcript.",
            },
            format="json",
        )
        assert review_res.status_code == status.HTTP_200_OK
        assert review_res.json()["tutor_status"] == "APPROVED"

        # Refresh tutor_user in DB & auth client so IsApprovedTutorCapability sees APPROVED
        tutor_user.refresh_from_db()
        tutor_client = _auth_client(tutor_user)

        avail_res = tutor_client.post(
            "/api/tutors/me/availability/",
            {
                "day_of_week": target_dow,
                "start_time": "14:00:00",
                "end_time": "17:00:00",
                "is_active": True,
            },
            format="json",
        )
        assert avail_res.status_code == status.HTTP_201_CREATED

        # ------------------------------------------------------------------
        # Step 5: Real unmocked recommendations & conflict-free slots
        # ------------------------------------------------------------------
        rec_res = student_client.get(
            "/api/tutors/recommendations/",
            {
                "subject_id": subject_id,
                "date_from": target_day.isoformat(),
                "date_to": target_day.isoformat(),
            },
        )
        assert rec_res.status_code == status.HTTP_200_OK
        recs = rec_res.json()
        assert len(recs) == 1
        rec_item = recs[0]
        assert rec_item["tutor_id"] == tutor_user.pk
        assert rec_item["achieved_grade"] == "A+"
        # 14:00-17:00 minus student's 14:00-15:00 class block = exactly 2 one-hour slots!
        assert rec_item["available_slot_count"] == 2
        assert rec_item["booked_hours"] == 0.0
        assert rec_item["next_available_slot"] is not None
        assert datetime.fromisoformat(
            rec_item["next_available_slot"]["start_at"]
        ).astimezone(KL_TZ).time() == time(15, 0)
        assert rec_item["score_breakdown"]["availability"] == 40.0
        assert rec_item["match_score"] > 0

        slots_res = student_client.get(
            "/api/scheduling/slots/",
            {
                "tutor_id": tutor_user.pk,
                "date_from": target_day.isoformat(),
                "date_to": target_day.isoformat(),
                "duration_minutes": 60,
            },
        )
        assert slots_res.status_code == status.HTTP_200_OK
        slots = slots_res.json()["slots"]
        assert len(slots) == 2
        chosen_slot = slots[0]  # [15:00, 16:00)

        # ------------------------------------------------------------------
        # Step 6: Targeted booking + competing PENDING request -> tutor sees real weak topics
        #         -> accept creates PG 19 GiST session & auto-expires competing request
        # ------------------------------------------------------------------
        req_res = student_client.post(
            "/api/tutoring/requests/",
            {
                "subject_id": subject_id,
                "topic_id": dp_topic_id,
                "learning_need": "Need help mastering DP state transitions.",
                "tutor_id": tutor_user.pk,
                "requested_start_at": chosen_slot["start_at"],
                "requested_end_at": chosen_slot["end_at"],
            },
            format="json",
            HTTP_X_CSRFTOKEN=student_csrf,
        )
        assert req_res.status_code == status.HTTP_201_CREATED
        main_req_id = req_res.json()["id"]
        assert req_res.json()["status"] == "PENDING"

        # Rival student submits competing PENDING request for the exact same tutor & slot
        rival_student = User.objects.create_user(
            email="e2e.rival@mmu.edu.my",
            password=TEST_PASSWORD,
            full_name="Rival Student",
            base_role=User.BaseRole.STUDENT,
        )
        rival_client = _auth_client(rival_student)
        rival_req_res = rival_client.post(
            "/api/tutoring/requests/",
            {
                "subject_id": subject_id,
                "topic_id": dp_topic_id,
                "learning_need": "Also want this 15:00 slot.",
                "tutor_id": tutor_user.pk,
                "requested_start_at": chosen_slot["start_at"],
                "requested_end_at": chosen_slot["end_at"],
            },
            format="json",
        )
        assert rival_req_res.status_code == status.HTTP_201_CREATED
        rival_req_id = rival_req_res.json()["id"]

        # Tutor lists incoming requests -> must see REAL student_weak_topics from diagnostics!
        tutor_reqs_res = tutor_client.get("/api/tutoring/requests/?mode=tutor")
        assert tutor_reqs_res.status_code == status.HTTP_200_OK
        tutor_reqs_by_id = {row["id"]: row for row in tutor_reqs_res.json()["results"]}
        assert main_req_id in tutor_reqs_by_id
        assert rival_req_id in tutor_reqs_by_id

        main_weak_topics = tutor_reqs_by_id[main_req_id]["student_weak_topics"]
        assert any(
            t["topic_id"] == dp_topic_id
            and t["classification"] == "WEAK"
            and t["accuracy"] == 0.0
            for t in main_weak_topics
        )

        # Tutor accepts main request -> GiST session created, rival request auto-expired!
        accept_res = tutor_client.post(f"/api/tutoring/requests/{main_req_id}/accept/")
        assert accept_res.status_code == status.HTTP_200_OK
        accept_data = accept_res.json()
        session_id = accept_data["session"]["id"]
        assert accept_data["request"]["status"] == "ACCEPTED"
        assert accept_data["session"]["status"] == "SCHEDULED"
        assert accept_data["expired_request_count"] == 1

        rival_req = TutoringRequest.objects.get(pk=rival_req_id)
        assert rival_req.status == TutoringRequest.Status.EXPIRED

        # Verify live /api/auth/me/ dashboard badges for both student and tutor
        me_student = student_client.get("/api/auth/me/").json()["dashboard_badges"]
        assert me_student["upcoming_sessions"] == 1
        assert me_student["pending_requests"] == 0

        me_tutor = tutor_client.get("/api/auth/me/").json()["dashboard_badges"]
        assert me_tutor["tutor_upcoming_sessions"] == 1
        assert me_tutor["incoming_requests"] == 0

        # ------------------------------------------------------------------
        # Step 7: Attendance + LearningProgress -> real quiz-baseline progress_delta -> Evaluation
        # ------------------------------------------------------------------
        # Advance session timestamps into the past so UC-21 attendance gate (start_at <= now) passes
        now = timezone.now()
        TutoringSession.objects.filter(pk=session_id).update(
            start_at=now - timedelta(hours=2),
            end_at=now - timedelta(hours=1),
        )

        att_res = tutor_client.post(
            f"/api/sessions/{session_id}/attendance/",
            {
                "attendance_status": "PRESENT",
                "tutor_present": True,
                "actual_duration_minutes": 60,
                "progress_entries": [
                    {
                        "topic_id": dp_topic_id,
                        "progress_score": 75,
                        "notes": "PRIVATE_NOTE_TOKEN_MEMOIZATION_BREAKTHROUGH",
                    }
                ],
            },
            format="json",
        )
        assert att_res.status_code == status.HTTP_201_CREATED
        assert att_res.json()["session_status"] == "COMPLETED"

        # Student checks /api/progress/summary/ -> real progress_delta vs 0.0% quiz baseline = +75.0
        prog_res = student_client.get("/api/progress/summary/")
        assert prog_res.status_code == status.HTTP_200_OK
        prog_data = prog_res.json()
        assert prog_data["student_id"] == student_id
        assert prog_data["total_sessions"] == 1
        assert prog_data["attended_sessions"] == 1
        assert prog_data["attendance_rate"] == 100.0
        assert prog_data["total_tutoring_hours"] == 1.0
        assert len(prog_data["timeline"]) == 1
        assert prog_data["timeline"][0]["progress_score"] == 75
        assert prog_data["timeline"][0]["progress_delta"] == 75.0

        # Verify unrated_completed_sessions == 1 before evaluation, 0 after evaluation
        assert (
            student_client.get("/api/auth/me/").json()["dashboard_badges"][
                "unrated_completed_sessions"
            ]
            == 1
        )

        eval_res = student_client.post(
            f"/api/sessions/{session_id}/evaluate/",
            {
                "rating": 5,
                "clarity_rating": 4,
                "feedback": "PRIVATE_FEEDBACK_TOKEN_EXCELLENT_EXPLANATION",
            },
            format="json",
            HTTP_X_CSRFTOKEN=student_csrf,
        )
        assert eval_res.status_code == status.HTTP_201_CREATED
        assert eval_res.json()["tutor_summary"]["avg_rating"] == 5.0
        assert eval_res.json()["tutor_summary"]["avg_clarity_rating"] == 4.0
        assert eval_res.json()["tutor_summary"]["review_count"] == 1

        assert (
            student_client.get("/api/auth/me/").json()["dashboard_badges"][
                "unrated_completed_sessions"
            ]
            == 0
        )

        # ------------------------------------------------------------------
        # Step 8: Coordinator analytics + de-identified CSV + Admin audit log trail
        # ------------------------------------------------------------------
        overview_res = coord_client.get(
            "/api/analytics/overview/",
            {"subject_id": subject_id},
        )
        assert overview_res.status_code == status.HTTP_200_OK
        overview = overview_res.json()
        assert overview["kpis"]["completed_sessions"] == 1
        assert overview["kpis"]["attendance_rate"] == 100.0
        assert overview["kpis"]["avg_rating"] == 5.0
        assert overview["kpis"]["avg_clarity_rating"] == 4.0
        assert overview["kpis"]["avg_mastery_score"] == 75.0
        assert overview["kpis"]["avg_mastery_delta"] == 75.0
        assert any(
            row["topic_id"] == dp_topic_id and row["flagged_percent"] == 100.0
            for row in overview["top_weak_topics"]
        )
        assert any(row["tutor_id"] == tutor_user.pk for row in overview["tutor_leaderboard"])

        csv_res = coord_client.get(
            "/api/analytics/export.csv",
            {"subject_id": subject_id},
        )
        assert csv_res.status_code == status.HTTP_200_OK
        assert "text/csv" in csv_res["Content-Type"]
        assert "unipeer-analytics.csv" in csv_res["Content-Disposition"]
        csv_text = csv_res.content.decode("utf-8")

        # De-identification assertions: ZERO student PII, notes, or feedback in CSV!
        for forbidden_pii in (
            "Siti Nurhaliza Learner",
            "e2e.student@mmu.edu.my",
            "1231199001",
            "PRIVATE_NOTE_TOKEN_MEMOIZATION_BREAKTHROUGH",
            "PRIVATE_FEEDBACK_TOKEN_EXCELLENT_EXPLANATION",
        ):
            assert forbidden_pii not in csv_text

        # System Admin verifies full governance AuditLog trail
        admin_client = _auth_client(admin_user)
        audit_res = admin_client.get("/api/admin/audit-logs/", {"page_size": 50})
        assert audit_res.status_code == status.HTTP_200_OK
        recorded_actions = {row["action"] for row in audit_res.json()["results"]}
        expected_actions = {
            "USER_REGISTERED",
            "SUBJECT_CREATED",
            "TOPIC_CREATED",
            "QUIZ_PUBLISHED",
            "TUTOR_APPROVED",
            "ANALYTICS_EXPORTED",
        }
        assert expected_actions.issubset(recorded_actions)


# ---------------------------------------------------------------------------
# 2. Coordinator Override (UC-27) Releasing PG 19 GiST Slot for Re-Booking
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestCoordinatorOverrideReleasesGistSlot:
    def test_uc27_override_cancels_logs_audit_and_frees_pg19_gist_slot(self):
        coordinator = User.objects.create_user(
            email="ov.coord@mmu.edu.my",
            password=TEST_PASSWORD,
            full_name="Override Coordinator",
            base_role=User.BaseRole.COORDINATOR,
        )
        student_a = User.objects.create_user(
            email="ov.studenta@mmu.edu.my",
            password=TEST_PASSWORD,
            full_name="Student A",
            base_role=User.BaseRole.STUDENT,
        )
        student_b = User.objects.create_user(
            email="ov.studentb@mmu.edu.my",
            password=TEST_PASSWORD,
            full_name="Student B",
            base_role=User.BaseRole.STUDENT,
        )
        tutor_user = User.objects.create_user(
            email="ov.tutor@mmu.edu.my",
            password=TEST_PASSWORD,
            full_name="Override Tutor",
            base_role=User.BaseRole.STUDENT,
            tutor_status=User.TutorStatus.APPROVED,
        )
        tutor_profile = TutorProfile.objects.create(
            user=tutor_user,
            bio="Tutor bio",
            statement="Tutor statement",
            max_weekly_hours=10,
        )
        subject = Subject.objects.create(
            code="CSC9202",
            title="Computer Networks",
            department="FCI",
        )
        TutorSubjectOffering.objects.create(
            tutor=tutor_profile,
            subject=subject,
            achieved_grade=TutorSubjectOffering.AchievedGrade.A,
            approval_status=TutorSubjectOffering.ApprovalStatus.APPROVED,
        )

        target_day = _future_weekday(days_ahead=4)
        TutorAvailability.objects.create(
            tutor=tutor_profile,
            day_of_week=target_day.weekday(),
            start_time=time(14, 0),
            end_time=time(15, 0),
            is_active=True,
        )
        slot_start = datetime.combine(target_day, time(14, 0), tzinfo=KL_TZ)
        slot_end = datetime.combine(target_day, time(15, 0), tzinfo=KL_TZ)

        c_a = _auth_client(student_a)
        c_b = _auth_client(student_b)
        c_tutor = _auth_client(tutor_user)
        c_coord = _auth_client(coordinator)

        # Student A books and Tutor accepts [14:00, 15:00)
        req_a = c_a.post(
            "/api/tutoring/requests/",
            {
                "subject_id": subject.pk,
                "learning_need": "TCP congestion control",
                "tutor_id": tutor_profile.pk,
                "requested_start_at": slot_start.isoformat(),
                "requested_end_at": slot_end.isoformat(),
            },
            format="json",
        )
        assert req_a.status_code == status.HTTP_201_CREATED
        acc_a = c_tutor.post(f"/api/tutoring/requests/{req_a.json()['id']}/accept/")
        assert acc_a.status_code == status.HTTP_200_OK
        session_a_id = acc_a.json()["session"]["id"]

        # While Session A is SCHEDULED, Student B sees 0 slots and cannot book that slot
        slots_before = c_b.get(
            "/api/scheduling/slots/",
            {
                "tutor_id": tutor_profile.pk,
                "date_from": target_day.isoformat(),
                "date_to": target_day.isoformat(),
            },
        )
        assert slots_before.status_code == status.HTTP_200_OK
        assert slots_before.json()["slots"] == []

        blocked_req_b = c_b.post(
            "/api/tutoring/requests/",
            {
                "subject_id": subject.pk,
                "learning_need": "Want same slot",
                "tutor_id": tutor_profile.pk,
                "requested_start_at": slot_start.isoformat(),
                "requested_end_at": slot_end.isoformat(),
            },
            format="json",
        )
        assert blocked_req_b.status_code == status.HTTP_409_CONFLICT

        # Coordinator override without reason fails with 400
        no_reason_res = c_coord.post(
            f"/api/sessions/{session_a_id}/cancel/",
            {"reason": "   "},
            format="json",
        )
        assert no_reason_res.status_code == status.HTTP_400_BAD_REQUEST

        # Coordinator overrides with mandatory reason -> CANCELLED + SESSION_OVERRIDDEN AuditLog
        override_res = c_coord.post(
            f"/api/sessions/{session_a_id}/cancel/",
            {"reason": "University lab maintenance reschedule"},
            format="json",
        )
        assert override_res.status_code == status.HTTP_200_OK
        assert override_res.json()["status"] == "CANCELLED"
        assert AuditLog.objects.filter(
            action="SESSION_OVERRIDDEN",
            entity_name="TutoringSession",
            entity_id=str(session_a_id),
        ).exists()

        # Slot is immediately freed in both slot engine AND PG 19 partial btree_gist constraint!
        slots_after = c_b.get(
            "/api/scheduling/slots/",
            {
                "tutor_id": tutor_profile.pk,
                "date_from": target_day.isoformat(),
                "date_to": target_day.isoformat(),
            },
        )
        assert slots_after.status_code == status.HTTP_200_OK
        assert len(slots_after.json()["slots"]) == 1

        req_b = c_b.post(
            "/api/tutoring/requests/",
            {
                "subject_id": subject.pk,
                "learning_need": "Rebooking freed slot",
                "tutor_id": tutor_profile.pk,
                "requested_start_at": slot_start.isoformat(),
                "requested_end_at": slot_end.isoformat(),
            },
            format="json",
        )
        assert req_b.status_code == status.HTTP_201_CREATED
        acc_b = c_tutor.post(f"/api/tutoring/requests/{req_b.json()['id']}/accept/")
        assert acc_b.status_code == status.HTTP_200_OK
        assert acc_b.json()["session"]["status"] == "SCHEDULED"


# ---------------------------------------------------------------------------
# 3. Cross-Module RBAC Matrix (All 4 Actors + Anonymous)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestCrossModuleRBACMatrix:
    def test_four_actor_rbac_matrix_across_all_modules(self):
        student = User.objects.create_user(
            email="rbac.student@mmu.edu.my",
            password=TEST_PASSWORD,
            full_name="RBAC Student",
            base_role=User.BaseRole.STUDENT,
        )
        tutor_user = User.objects.create_user(
            email="rbac.tutor@mmu.edu.my",
            password=TEST_PASSWORD,
            full_name="RBAC Tutor",
            base_role=User.BaseRole.STUDENT,
            tutor_status=User.TutorStatus.APPROVED,
        )
        TutorProfile.objects.create(user=tutor_user, max_weekly_hours=8)
        coordinator = User.objects.create_user(
            email="rbac.coord@mmu.edu.my",
            password=TEST_PASSWORD,
            full_name="RBAC Coord",
            base_role=User.BaseRole.COORDINATOR,
        )
        admin_user = User.objects.create_user(
            email="rbac.admin@mmu.edu.my",
            password=TEST_PASSWORD,
            full_name="RBAC Admin",
            base_role=User.BaseRole.ADMIN,
            is_staff=True,
        )

        clients = {
            "anon": APIClient(),
            "student": _auth_client(student),
            "tutor": _auth_client(tutor_user),
            "coord": _auth_client(coordinator),
            "admin": _auth_client(admin_user),
        }

        # Endpoint -> allowed roles (GET)
        read_matrix: list[tuple[str, set[str]]] = [
            ("/api/profile/", {"student", "tutor", "coord", "admin"}),
            ("/api/catalog/subjects/", {"student", "tutor", "coord", "admin"}),
            ("/api/tutors/me/availability/", {"tutor"}),
            ("/api/diagnostics/weak-topics/", {"student", "tutor"}),
            ("/api/coordinator/tutors/", {"coord"}),
            ("/api/coordinator/quizzes/", {"coord"}),
            ("/api/analytics/overview/", {"coord"}),
            ("/api/admin/users/", {"admin"}),
            ("/api/admin/audit-logs/", {"admin"}),
        ]

        for path, allowed in read_matrix:
            for role, client in clients.items():
                resp = client.get(path)
                if role in allowed:
                    assert resp.status_code == status.HTTP_200_OK, (
                        f"Expected 200 for {role} on GET {path}, got {resp.status_code}"
                    )
                else:
                    assert resp.status_code in (
                        status.HTTP_401_UNAUTHORIZED,
                        status.HTTP_403_FORBIDDEN,
                    ), f"Expected 401/403 for {role} on GET {path}, got {resp.status_code}"

        # Write RBAC: only Coordinator may create subjects; only Admin may create admin users
        for role, client in clients.items():
            subj_resp = client.post(
                "/api/catalog/subjects/",
                {"code": f"RBAC{role[:3].upper()}", "title": "RBAC Subj", "department": "FCI"},
                format="json",
            )
            if role == "coord":
                assert subj_resp.status_code == status.HTTP_201_CREATED
            else:
                assert subj_resp.status_code in (
                    status.HTTP_401_UNAUTHORIZED,
                    status.HTTP_403_FORBIDDEN,
                )


# ---------------------------------------------------------------------------
# 4. Seeded Demo Data End-to-End Smoke & Query Efficiency Check
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestSeededDemoDataAllModules:
    def test_seed_demo_data_idempotent_and_all_four_actors_endpoints_live(
        self,
        django_assert_num_queries,
    ):
        call_command("seed_demo_data")
        call_command("seed_demo_data")

        csc = Subject.objects.get(code="CSC2104")
        assert Topic.objects.filter(subject=csc).count() == 3

        # 1. Student actor (full CSRF + Session cookie login)
        c_student, _ = _csrf_login("student@mmu.edu.my", DEMO_PASSWORD)
        assert c_student.get("/api/auth/me/").status_code == status.HTTP_200_OK
        assert c_student.get("/api/catalog/subjects/").status_code == status.HTTP_200_OK
        assert c_student.get("/api/diagnostics/quizzes/").status_code == status.HTTP_200_OK

        weak_res = c_student.get("/api/diagnostics/weak-topics/")
        assert weak_res.status_code == status.HTTP_200_OK
        assert any(row["classification"] == "WEAK" for row in weak_res.json())

        rec_res = c_student.get(f"/api/tutors/recommendations/?subject_id={csc.pk}")
        assert rec_res.status_code == status.HTTP_200_OK
        assert len(rec_res.json()) >= 1
        assert rec_res.json()[0]["available_slot_count"] > 0

        prog_res = c_student.get("/api/progress/summary/")
        assert prog_res.status_code == status.HTTP_200_OK
        assert prog_res.json()["attended_sessions"] >= 1

        # 2. Peer Tutor actor
        c_tutor, _ = _csrf_login("tutor@mmu.edu.my", DEMO_PASSWORD)
        assert c_tutor.get("/api/tutors/me/").status_code == status.HTTP_200_OK
        assert c_tutor.get("/api/tutors/me/availability/").status_code == status.HTTP_200_OK
        tutor_reqs = c_tutor.get("/api/tutoring/requests/?mode=tutor")
        assert tutor_reqs.status_code == status.HTTP_200_OK
        assert len(tutor_reqs.json()["results"]) >= 1
        assert c_tutor.get("/api/sessions/?mode=tutor").status_code == status.HTTP_200_OK

        # 3. Academic Coordinator actor (plus O(1) analytics query count check)
        c_coord, _ = _csrf_login("coordinator@mmu.edu.my", DEMO_PASSWORD)
        assert c_coord.get("/api/coordinator/tutors/").status_code == status.HTTP_200_OK
        assert c_coord.get("/api/coordinator/quizzes/").status_code == status.HTTP_200_OK

        # 2 session-auth queries (django_session + accounts_user) + 11 analytics SQL queries = 13
        with django_assert_num_queries(13):
            ov_res = c_coord.get("/api/analytics/overview/")
        assert ov_res.status_code == status.HTTP_200_OK
        assert ov_res.json()["kpis"]["completed_sessions"] >= 1

        csv_res = c_coord.get("/api/analytics/export.csv")
        assert csv_res.status_code == status.HTTP_200_OK
        assert "student@mmu.edu.my" not in csv_res.content.decode("utf-8")

        # 4. System Admin actor
        c_admin, _ = _csrf_login("admin@mmu.edu.my", DEMO_PASSWORD)
        users_res = c_admin.get("/api/admin/users/")
        assert users_res.status_code == status.HTTP_200_OK
        assert users_res.json()["count"] == 4
        audit_res = c_admin.get("/api/admin/audit-logs/")
        assert audit_res.status_code == status.HTTP_200_OK
        assert any(row["action"] == "SYSTEM_SEEDED" for row in audit_res.json()["results"])
