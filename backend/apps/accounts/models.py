"""Account, academic profile, and append-only audit log models."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.contrib.auth.models import PermissionsMixin
from django.core.exceptions import PermissionDenied
from django.db import models
from django.db.models import CheckConstraint, Q, UniqueConstraint
from django.db.models.functions import Lower


class UserManager(BaseUserManager["User"]):
    """Custom manager using case-insensitive email as the unique identifier."""

    @classmethod
    def normalize_email(cls, email: str | None) -> str:
        return (email or "").strip().lower()

    def create_user(
        self,
        email: str,
        password: str | None = None,
        **extra_fields: Any,
    ) -> User:
        if not email:
            raise ValueError("Users must have an email address.")
        normalized_email = self.normalize_email(email)
        extra_fields.setdefault("base_role", User.BaseRole.STUDENT)
        extra_fields.setdefault("tutor_status", User.TutorStatus.NONE)
        extra_fields.setdefault("is_active", True)
        extra_fields.setdefault("is_staff", False)
        extra_fields.setdefault("is_superuser", False)

        user = self.model(email=normalized_email, **extra_fields)
        if password:
            user.set_password(password)
        else:
            user.set_unusable_password()
        user.save(using=self._db)
        return user

    def create_superuser(
        self,
        email: str,
        password: str | None = None,
        **extra_fields: Any,
    ) -> User:
        extra_fields.setdefault("base_role", User.BaseRole.ADMIN)
        extra_fields.setdefault("tutor_status", User.TutorStatus.NONE)
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        extra_fields.setdefault("is_active", True)

        if extra_fields.get("is_staff") is not True:
            raise ValueError("Superuser must have is_staff=True.")
        if extra_fields.get("is_superuser") is not True:
            raise ValueError("Superuser must have is_superuser=True.")
        if extra_fields.get("base_role") != User.BaseRole.ADMIN:
            raise ValueError("Superuser must have base_role='ADMIN'.")
        return self.create_user(email=email, password=password, **extra_fields)


class User(AbstractBaseUser, PermissionsMixin):
    """UniPeer user with explicit base role and student-scoped tutor capability."""

    class BaseRole(models.TextChoices):
        STUDENT = "STUDENT", "Student"
        COORDINATOR = "COORDINATOR", "Academic Coordinator"
        ADMIN = "ADMIN", "System Admin"

    class TutorStatus(models.TextChoices):
        NONE = "NONE", "None"
        PENDING = "PENDING", "Pending"
        APPROVED = "APPROVED", "Approved"
        REJECTED = "REJECTED", "Rejected"
        SUSPENDED = "SUSPENDED", "Suspended"

    email = models.EmailField(unique=True)
    full_name = models.CharField(max_length=150)
    base_role = models.CharField(
        max_length=20,
        choices=BaseRole.choices,
        default=BaseRole.STUDENT,
    )
    tutor_status = models.CharField(
        max_length=20,
        choices=TutorStatus.choices,
        default=TutorStatus.NONE,
    )
    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = UserManager()

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = ["full_name"]

    class Meta:
        db_table = "accounts_user"
        ordering = ["-created_at", "id"]
        constraints = [
            UniqueConstraint(Lower("email"), name="uniq_accounts_user_email_lower"),
            CheckConstraint(
                condition=Q(base_role__in=["STUDENT", "COORDINATOR", "ADMIN"]),
                name="chk_accounts_user_base_role",
            ),
            CheckConstraint(
                condition=Q(
                    tutor_status__in=["NONE", "PENDING", "APPROVED", "REJECTED", "SUSPENDED"]
                ),
                name="chk_accounts_user_tutor_status",
            ),
            CheckConstraint(
                condition=Q(base_role="STUDENT") | Q(tutor_status="NONE"),
                name="chk_accounts_user_non_student_no_tutor_status",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.full_name} <{self.email}>"

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.email:
            self.email = self.email.strip().lower()
        super().save(*args, **kwargs)

    @property
    def is_student(self) -> bool:
        return self.base_role == self.BaseRole.STUDENT

    @property
    def is_approved_tutor(self) -> bool:
        return (
            self.base_role == self.BaseRole.STUDENT
            and self.tutor_status == self.TutorStatus.APPROVED
        )

    @property
    def is_coordinator(self) -> bool:
        return self.base_role == self.BaseRole.COORDINATOR

    @property
    def is_system_admin(self) -> bool:
        return self.base_role == self.BaseRole.ADMIN

    @property
    def capabilities(self) -> dict[str, bool]:
        return {
            "is_student": self.is_student,
            "is_approved_tutor": self.is_approved_tutor,
            "is_coordinator": self.is_coordinator,
            "is_system_admin": self.is_system_admin,
            "can_apply_tutor": self.is_student
            and self.tutor_status in {self.TutorStatus.NONE, self.TutorStatus.REJECTED},
        }


class AcademicProfile(models.Model):
    """Academic metadata for student users."""

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="academic_profile",
    )
    student_id_no = models.CharField(max_length=32, unique=True)
    program = models.CharField(max_length=150)
    year_of_study = models.SmallIntegerField()
    cgpa = models.DecimalField(max_digits=3, decimal_places=2)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "academic_profile"
        constraints = [
            CheckConstraint(
                condition=Q(cgpa__gte=Decimal("0.00"), cgpa__lte=Decimal("4.00")),
                name="chk_academic_profile_cgpa_range",
            ),
            CheckConstraint(
                condition=Q(year_of_study__gte=1, year_of_study__lte=6),
                name="chk_academic_profile_year_range",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.student_id_no} ({self.program})"


class AuditLogQuerySet(models.QuerySet):
    """Blocks bulk update and delete mutations to enforce append-only audit logs."""

    def update(self, **kwargs: Any) -> int:
        raise PermissionDenied("AuditLog is append-only and cannot be updated.")

    def delete(self) -> tuple[int, dict[str, int]]:
        raise PermissionDenied("AuditLog is append-only and cannot be deleted.")

    def bulk_update(self, objs: Any, fields: Any, batch_size: int | None = None) -> int:
        raise PermissionDenied("AuditLog is append-only and cannot be updated.")


class AuditLog(models.Model):
    """Append-only system audit trail (NFR-08)."""

    user = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="audit_logs",
    )
    action = models.CharField(max_length=64)
    entity_name = models.CharField(max_length=64)
    entity_id = models.CharField(max_length=64)
    summary = models.CharField(max_length=255)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = AuditLogQuerySet.as_manager()

    class Meta:
        db_table = "audit_log"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["action", "-created_at"], name="idx_audit_action_created"),
            models.Index(
                fields=["entity_name", "entity_id", "-created_at"],
                name="idx_audit_entity_created",
            ),
            models.Index(fields=["-created_at"], name="idx_audit_created_desc"),
        ]

    def __str__(self) -> str:
        return f"[{self.action}] {self.entity_name}#{self.entity_id}"

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding or self.pk is not None:
            raise PermissionDenied("AuditLog is append-only and cannot be updated.")
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, int]]:
        raise PermissionDenied("AuditLog is append-only and cannot be deleted.")
