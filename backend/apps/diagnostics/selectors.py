"""Cross-module selector stubs for diagnostic weak-topic computation (implemented in Stage 2)."""

from __future__ import annotations

from typing import Any

WEAK_TOPIC_THRESHOLD = 70.0


def get_student_weak_topics(
    student_id: int,
    subject_id: int | None = None,
) -> list[dict[str, Any]]:
    """Return latest diagnostic weak topics for a student.

    Implemented in Stage 2 by the diagnostics module. Expected item shape:
    {
        "topic_id": int,
        "topic_name": str,
        "subject_id": int,
        "subject_code": str,
        "accuracy": float,
        "classification": "WEAK" | "MODERATE" | "STRONG",
    }
    """
    return []
