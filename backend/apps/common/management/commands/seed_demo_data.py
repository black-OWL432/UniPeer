"""Idempotent demo seeder populating MMU UniPeer data across all 19 tables."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import AcademicProfile, AuditLog, User
from apps.accounts.services import record_audit_log
from apps.catalog.models import Subject, Topic, TutorProfile, TutorSubjectOffering
from apps.diagnostics.models import (
    DiagnosticQuiz,
    QuizAnswer,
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
DEMO_PASSWORD = "UniPeer123!"


def _next_weekday(base_date: date, weekday: int) -> date:
    days_ahead = (weekday - base_date.weekday()) % 7
    if days_ahead == 0:
        days_ahead = 7
    return base_date + timedelta(days=days_ahead)


def _prev_weekday(base_date: date, weekday: int) -> date:
    days_back = (base_date.weekday() - weekday) % 7
    if days_back == 0:
        days_back = 7
    return base_date - timedelta(days=days_back)


class Command(BaseCommand):
    help = (
        "Seed idempotent MMU demo data "
        "(subjects, topics, 4 actors, timetables, quizzes, sessions)."
    )

    @transaction.atomic
    def handle(self, *args, **options):
        now = timezone.now()
        today_kl = timezone.localdate()

        # 1. Seed 4 primary actor accounts
        admin_user = self._upsert_user(
            email="admin@mmu.edu.my",
            full_name="Dr. Amirul System Admin",
            base_role=User.BaseRole.ADMIN,
            tutor_status=User.TutorStatus.NONE,
            is_staff=True,
            is_superuser=True,
        )
        coordinator = self._upsert_user(
            email="coordinator@mmu.edu.my",
            full_name="Assoc. Prof. Farah Coordinator",
            base_role=User.BaseRole.COORDINATOR,
            tutor_status=User.TutorStatus.NONE,
            is_staff=False,
            is_superuser=False,
        )
        tutor_user = self._upsert_user(
            email="tutor@mmu.edu.my",
            full_name="Aiman Hakim",
            base_role=User.BaseRole.STUDENT,
            tutor_status=User.TutorStatus.APPROVED,
            is_staff=False,
            is_superuser=False,
        )
        student_user = self._upsert_user(
            email="student@mmu.edu.my",
            full_name="Mei Ling Tan",
            base_role=User.BaseRole.STUDENT,
            tutor_status=User.TutorStatus.NONE,
            is_staff=False,
            is_superuser=False,
        )

        AcademicProfile.objects.update_or_create(
            user=tutor_user,
            defaults={
                "student_id_no": "1211101001",
                "program": "B.Sc. (Hons.) Computer Science",
                "year_of_study": 3,
                "cgpa": Decimal("3.88"),
            },
        )
        AcademicProfile.objects.update_or_create(
            user=student_user,
            defaults={
                "student_id_no": "1221102045",
                "program": "B.Sc. (Hons.) Software Engineering",
                "year_of_study": 2,
                "cgpa": Decimal("3.25"),
            },
        )

        tutor_profile, _ = TutorProfile.objects.update_or_create(
            user=tutor_user,
            defaults={
                "bio": "Year 3 CS student specializing in algorithms and relational databases.",
                "statement": (
                    "Passionate about helping peers master core FCI computing foundations."
                ),
                "max_weekly_hours": 10,
                "approved_by": coordinator,
                "approved_at": now - timedelta(days=30),
                "review_reason": "Strong academic transcript and clear tutoring statement.",
            },
        )

        # 2. Seed MMU subjects & topics
        catalog_spec = [
            (
                "CSC2104",
                "Data Structures and Algorithms",
                "Faculty of Computing and Informatics",
                [
                    ("Binary Search Trees", Topic.Difficulty.MEDIUM),
                    ("Graph Traversal (BFS/DFS)", Topic.Difficulty.HARD),
                    ("Hash Tables & Collision Resolution", Topic.Difficulty.MEDIUM),
                ],
            ),
            (
                "CDS2214",
                "Database Systems",
                "Faculty of Computing and Informatics",
                [
                    ("Relational Normalization (1NF-BCNF)", Topic.Difficulty.MEDIUM),
                    ("SQL Joins & Subqueries", Topic.Difficulty.EASY),
                    ("Transactions & Concurrency Control", Topic.Difficulty.HARD),
                ],
            ),
            (
                "CSE6214",
                "Software Engineering Fundamentals",
                "Faculty of Computing and Informatics",
                [
                    ("Requirements Engineering & Use Cases", Topic.Difficulty.EASY),
                    ("UML Architecture & ERD Modeling", Topic.Difficulty.MEDIUM),
                    ("Software Testing & Verification", Topic.Difficulty.MEDIUM),
                ],
            ),
            (
                "MAT2013",
                "Discrete Mathematics",
                "Faculty of Computing and Informatics",
                [
                    ("Propositional & Predicate Logic", Topic.Difficulty.EASY),
                    ("Graph Theory & Trees", Topic.Difficulty.MEDIUM),
                    ("Combinatorics & Recurrence Relations", Topic.Difficulty.HARD),
                ],
            ),
        ]

        subjects: dict[str, Subject] = {}
        topics_by_key: dict[tuple[str, str], Topic] = {}
        for code, title, department, topic_defs in catalog_spec:
            subject, _ = Subject.objects.update_or_create(
                code=code,
                defaults={"title": title, "department": department, "is_active": True},
            )
            subjects[code] = subject
            for topic_name, difficulty in topic_defs:
                topic, _ = Topic.objects.update_or_create(
                    subject=subject,
                    name=topic_name,
                    defaults={"difficulty": difficulty},
                )
                topics_by_key[(code, topic_name)] = topic

        # 3. Tutor subject offerings
        offerings_spec = [
            (
                "CSC2104",
                TutorSubjectOffering.AchievedGrade.A_PLUS,
                TutorSubjectOffering.ApprovalStatus.APPROVED,
                coordinator,
                now - timedelta(days=30),
                "Verified transcript grade A+.",
            ),
            (
                "CDS2214",
                TutorSubjectOffering.AchievedGrade.A,
                TutorSubjectOffering.ApprovalStatus.APPROVED,
                coordinator,
                now - timedelta(days=30),
                "Verified transcript grade A.",
            ),
            (
                "CSE6214",
                TutorSubjectOffering.AchievedGrade.A_MINUS,
                TutorSubjectOffering.ApprovalStatus.PENDING,
                None,
                None,
                "",
            ),
        ]
        for code, grade, approval_status, reviewer, reviewed_at, reason in offerings_spec:
            TutorSubjectOffering.objects.update_or_create(
                tutor=tutor_profile,
                subject=subjects[code],
                defaults={
                    "achieved_grade": grade,
                    "approval_status": approval_status,
                    "reviewed_by": reviewer,
                    "reviewed_at": reviewed_at,
                    "review_reason": reason,
                },
            )

        # 4. Timetables (non-overlapping per user & day)
        class_blocks_spec = [
            (student_user, DayOfWeek.MONDAY, time(9, 0), time(11, 0), "CSC2104 Lecture"),
            (student_user, DayOfWeek.WEDNESDAY, time(10, 0), time(12, 0), "CSE6214 Tutorial"),
            (tutor_user, DayOfWeek.MONDAY, time(10, 0), time(12, 0), "FYP Seminar"),
            (tutor_user, DayOfWeek.THURSDAY, time(9, 0), time(11, 0), "Distributed Systems"),
        ]
        for owner, day_of_week, start_t, end_t, label in class_blocks_spec:
            WeeklyClassBlock.objects.update_or_create(
                user=owner,
                day_of_week=day_of_week,
                start_time=start_t,
                end_time=end_t,
                defaults={"label": label},
            )

        # 5. Tutor availability windows (non-overlapping active windows)
        availability_spec = [
            (DayOfWeek.TUESDAY, time(14, 0), time(17, 0)),
            (DayOfWeek.THURSDAY, time(14, 0), time(17, 0)),
            (DayOfWeek.FRIDAY, time(10, 0), time(13, 0)),
        ]
        for day_of_week, start_t, end_t in availability_spec:
            TutorAvailability.objects.update_or_create(
                tutor=tutor_profile,
                day_of_week=day_of_week,
                start_time=start_t,
                end_time=end_t,
                defaults={"is_active": True},
            )

        # 6. Published diagnostic quizzes + sample student attempt
        csc_quiz = self._seed_quiz(
            subject=subjects["CSC2104"],
            creator=coordinator,
            title="CSC2104 Diagnostic Readiness Quiz",
            published_at=now - timedelta(days=20),
            questions=[
                (
                    1,
                    topics_by_key[("CSC2104", "Binary Search Trees")],
                    QuizQuestion.Difficulty.MEDIUM,
                    (
                        "Which traversal visits a Binary Search Tree's nodes "
                        "in sorted ascending order?"
                    ),
                    [
                        (1, "Pre-order traversal", False),
                        (2, "In-order traversal", True),
                        (3, "Post-order traversal", False),
                        (4, "Level-order traversal", False),
                    ],
                ),
                (
                    2,
                    topics_by_key[("CSC2104", "Graph Traversal (BFS/DFS)")],
                    QuizQuestion.Difficulty.HARD,
                    "Which data structure is used by Breadth-First Search (BFS) to explore levels?",
                    [
                        (1, "Stack", False),
                        (2, "Queue", True),
                        (3, "Priority Queue", False),
                        (4, "Disjoint Set", False),
                    ],
                ),
                (
                    3,
                    topics_by_key[("CSC2104", "Hash Tables & Collision Resolution")],
                    QuizQuestion.Difficulty.MEDIUM,
                    "What is the average-case lookup time complexity of a well-sized hash table?",
                    [
                        (1, "O(1)", True),
                        (2, "O(log n)", False),
                        (3, "O(n)", False),
                        (4, "O(n log n)", False),
                    ],
                ),
            ],
        )

        self._seed_quiz(
            subject=subjects["CDS2214"],
            creator=coordinator,
            title="CDS2214 Database Foundations Quiz",
            published_at=now - timedelta(days=15),
            questions=[
                (
                    1,
                    topics_by_key[("CDS2214", "Relational Normalization (1NF-BCNF)")],
                    QuizQuestion.Difficulty.MEDIUM,
                    "Which normal form eliminates transitive dependencies on non-prime attributes?",
                    [
                        (1, "1NF", False),
                        (2, "2NF", False),
                        (3, "3NF", True),
                        (4, "0NF", False),
                    ],
                ),
                (
                    2,
                    topics_by_key[("CDS2214", "SQL Joins & Subqueries")],
                    QuizQuestion.Difficulty.EASY,
                    (
                        "Which SQL join returns all rows from the left table "
                        "and matched rows from the right?"
                    ),
                    [
                        (1, "INNER JOIN", False),
                        (2, "LEFT OUTER JOIN", True),
                        (3, "CROSS JOIN", False),
                        (4, "RIGHT OUTER JOIN", False),
                    ],
                ),
                (
                    3,
                    topics_by_key[("CDS2214", "Transactions & Concurrency Control")],
                    QuizQuestion.Difficulty.HARD,
                    (
                        "Which ACID property guarantees that concurrent transactions "
                        "leave a consistent state?"
                    ),
                    [
                        (1, "Atomicity", False),
                        (2, "Isolation", True),
                        (3, "Durability", False),
                        (4, "Normalization", False),
                    ],
                ),
            ],
        )

        if not QuizAttempt.objects.filter(quiz=csc_quiz, student=student_user).exists():
            attempt = QuizAttempt.objects.create(
                quiz=csc_quiz,
                student=student_user,
                score=Decimal("66.67"),
            )
            csc_questions = list(
                csc_quiz.questions.prefetch_related("options").order_by("position")
            )
            # Student answers Q1 and Q3 correctly, misses Q2 (Graph Traversal -> weak topic!)
            for q in csc_questions:
                opts = list(q.options.order_by("position"))
                if q.position == 2:
                    chosen = next(opt for opt in opts if not opt.is_correct)
                else:
                    chosen = next(opt for opt in opts if opt.is_correct)
                QuizAnswer.objects.create(
                    attempt=attempt,
                    question=q,
                    option=chosen,
                    is_correct=chosen.is_correct,
                )

        # 7. Sample requests, sessions, attendance, learning progress & evaluation
        past_tuesday = _prev_weekday(today_kl, DayOfWeek.TUESDAY)
        past_start = datetime.combine(past_tuesday, time(14, 0), tzinfo=KL_TZ)
        past_end = datetime.combine(past_tuesday, time(15, 0), tzinfo=KL_TZ)

        completed_req, _ = TutoringRequest.objects.get_or_create(
            student=student_user,
            subject=subjects["CSC2104"],
            learning_need="Need walkthrough on BFS/DFS graph traversal and recursion tracing.",
            defaults={
                "tutor": tutor_profile,
                "topic": topics_by_key[("CSC2104", "Graph Traversal (BFS/DFS)")],
                "requested_start_at": past_start,
                "requested_end_at": past_end,
                "status": TutoringRequest.Status.ACCEPTED,
            },
        )
        completed_session, _ = TutoringSession.objects.get_or_create(
            request=completed_req,
            defaults={
                "student": student_user,
                "tutor": tutor_profile,
                "start_at": completed_req.requested_start_at or past_start,
                "end_at": completed_req.requested_end_at or past_end,
                "status": TutoringSession.Status.COMPLETED,
            },
        )
        Attendance.objects.update_or_create(
            session=completed_session,
            defaults={
                "attendance_status": Attendance.AttendanceStatus.PRESENT,
                "tutor_present": True,
                "actual_duration_minutes": 60,
                "marked_by": tutor_user,
            },
        )
        if not LearningProgress.objects.filter(session=completed_session).exists():
            LearningProgress.objects.create(
                session=completed_session,
                topic=topics_by_key[("CSC2104", "Graph Traversal (BFS/DFS)")],
                notes="Practiced BFS queue states and adjacency list traversal cleanly.",
                progress_score=78,
            )
        TutorEvaluation.objects.update_or_create(
            session=completed_session,
            defaults={
                "rating": 5,
                "clarity_rating": 5,
                "feedback": "Very clear step-by-step diagramming of BFS queue states.",
            },
        )

        # Upcoming scheduled session
        next_tuesday = _next_weekday(today_kl, DayOfWeek.TUESDAY)
        upcoming_start = datetime.combine(next_tuesday, time(14, 0), tzinfo=KL_TZ)
        upcoming_end = datetime.combine(next_tuesday, time(15, 0), tzinfo=KL_TZ)

        upcoming_req, _ = TutoringRequest.objects.get_or_create(
            student=student_user,
            subject=subjects["CSC2104"],
            learning_need="Follow-up practice on Binary Search Tree deletion edge cases.",
            defaults={
                "tutor": tutor_profile,
                "topic": topics_by_key[("CSC2104", "Binary Search Trees")],
                "requested_start_at": upcoming_start,
                "requested_end_at": upcoming_end,
                "status": TutoringRequest.Status.ACCEPTED,
            },
        )
        TutoringSession.objects.get_or_create(
            request=upcoming_req,
            defaults={
                "student": student_user,
                "tutor": tutor_profile,
                "start_at": upcoming_req.requested_start_at or upcoming_start,
                "end_at": upcoming_req.requested_end_at or upcoming_end,
                "status": TutoringSession.Status.SCHEDULED,
            },
        )

        # Pending booking request
        next_thursday = _next_weekday(today_kl, DayOfWeek.THURSDAY)
        pending_start = datetime.combine(next_thursday, time(14, 0), tzinfo=KL_TZ)
        pending_end = datetime.combine(next_thursday, time(15, 0), tzinfo=KL_TZ)
        TutoringRequest.objects.get_or_create(
            student=student_user,
            subject=subjects["CDS2214"],
            learning_need="Help decomposing relations into 3NF and BCNF.",
            defaults={
                "tutor": tutor_profile,
                "topic": topics_by_key[("CDS2214", "Relational Normalization (1NF-BCNF)")],
                "requested_start_at": pending_start,
                "requested_end_at": pending_end,
                "status": TutoringRequest.Status.PENDING,
            },
        )

        # Open support request (unassigned tutor)
        TutoringRequest.objects.get_or_create(
            student=student_user,
            subject=subjects["MAT2013"],
            learning_need="Looking for peer guidance on recurrence relations and induction.",
            defaults={
                "tutor": None,
                "topic": topics_by_key[("MAT2013", "Combinatorics & Recurrence Relations")],
                "requested_start_at": None,
                "requested_end_at": None,
                "status": TutoringRequest.Status.OPEN,
            },
        )

        # 8. Idempotent initial audit log entry
        if not AuditLog.objects.filter(
            action="SYSTEM_SEEDED",
            entity_name="System",
            entity_id="demo",
        ).exists():
            record_audit_log(
                user=admin_user,
                action="SYSTEM_SEEDED",
                entity_name="System",
                entity_id="demo",
                summary="Initialized UniPeer demo catalog, actors, quizzes, and sample sessions.",
                metadata={"subjects": list(subjects.keys())},
            )

        self.stdout.write(
            self.style.SUCCESS(
                "UniPeer demo data seeded cleanly "
                "(accounts: admin@mmu.edu.my, coordinator@mmu.edu.my, "
                "tutor@mmu.edu.my, student@mmu.edu.my | password: UniPeer123!)."
            )
        )

    def _upsert_user(
        self,
        *,
        email: str,
        full_name: str,
        base_role: str,
        tutor_status: str,
        is_staff: bool,
        is_superuser: bool,
    ) -> User:
        user, created = User.objects.get_or_create(
            email=email.lower(),
            defaults={
                "full_name": full_name,
                "base_role": base_role,
                "tutor_status": tutor_status,
                "is_active": True,
                "is_staff": is_staff,
                "is_superuser": is_superuser,
            },
        )
        if created:
            user.set_password(DEMO_PASSWORD)
            user.save(update_fields=["password"])
        else:
            changed = False
            for field, value in (
                ("full_name", full_name),
                ("base_role", base_role),
                ("tutor_status", tutor_status),
                ("is_active", True),
                ("is_staff", is_staff),
                ("is_superuser", is_superuser),
            ):
                if getattr(user, field) != value:
                    setattr(user, field, value)
                    changed = True
            if changed:
                user.save()
        return user

    def _seed_quiz(
        self,
        *,
        subject: Subject,
        creator: User,
        title: str,
        published_at: datetime,
        questions: list[tuple[int, Topic, str, str, list[tuple[int, str, bool]]]],
    ) -> DiagnosticQuiz:
        quiz, _ = DiagnosticQuiz.objects.get_or_create(
            subject=subject,
            title=title,
            version=1,
            defaults={
                "created_by": creator,
                "published_by": creator,
                "status": DiagnosticQuiz.Status.PUBLISHED,
                "published_at": published_at,
            },
        )
        for q_pos, topic, difficulty, q_text, options in questions:
            question, _ = QuizQuestion.objects.update_or_create(
                quiz=quiz,
                position=q_pos,
                defaults={
                    "topic": topic,
                    "difficulty": difficulty,
                    "question_text": q_text,
                },
            )
            # Clear existing correct flags first only if changing which option is correct
            for opt_pos, opt_text, is_correct in options:
                QuizOption.objects.update_or_create(
                    question=question,
                    position=opt_pos,
                    defaults={
                        "option_text": opt_text,
                        "is_correct": is_correct,
                    },
                )
        return quiz
