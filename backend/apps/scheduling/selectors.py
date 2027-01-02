"""Cross-module selector stubs for slot computation and weekly capacity (Stage 2)."""

from __future__ import annotations

from datetime import date
from typing import Any


def compute_available_slots(
    tutor_id: int,
    student_id: int,
    date_from: date,
    date_to: date,
    duration_minutes: int = 60,
) -> list[dict[str, Any]]:
    """Return conflict-free candidate slots for a tutor-student pair.

    Implemented in Stage 2 by the scheduling module. Expected item shape:
    {
        "start_at": datetime,
        "end_at": datetime,
    }
    """
    return []


def get_tutor_weekly_booked_hours(tutor_id: int, reference_date: date) -> float:
    """Return total SCHEDULED + COMPLETED hours booked for a tutor in the ISO week.

    Implemented in Stage 2 by the scheduling module.
    """
    return 0.0
