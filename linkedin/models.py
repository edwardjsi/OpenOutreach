# linkedin/models.py
from __future__ import annotations

import logging
from datetime import date, timedelta

from django.contrib.auth.models import User
from django.db import models
from django.utils import timezone

logger = logging.getLogger(__name__)

# action_type → (daily_limit_field, weekly_limit_field)
_RATE_LIMIT_FIELDS = {
    "connect": ("connect_daily_limit", "connect_weekly_limit"),
    "follow_up": ("follow_up_daily_limit", None),
}


class SiteConfig(models.Model):
    """Singleton model for global site configuration (LLM keys, etc.)."""

    class LLMProvider(models.TextChoices):
        OPENAI = "openai", "OpenAI"
        ANTHROPIC = "anthropic", "Anthropic"
        GOOGLE = "google", "Google"
        GROQ = "groq", "Groq"
        MISTRAL = "mistral", "Mistral"
        COHERE = "cohere", "Cohere"
        OPENAI_COMPATIBLE = "openai_compatible", "OpenAI-compatible"

    llm_provider = models.CharField(
        max_length=32,
        choices=LLMProvider.choices,
        default=LLMProvider.OPENAI,
    )
    llm_api_key = models.CharField(max_length=500, blank=True, default="")
    ai_model = models.CharField(max_length=200, blank=True, default="")
    llm_api_base = models.CharField(max_length=500, blank=True, default="")

    class Meta:
        app_label = "linkedin"
        verbose_name = "Site Configuration"
        verbose_name_plural = "Site Configuration"

    def __str__(self):
        return "Site Configuration"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls) -> "SiteConfig":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class Campaign(models.Model):
    class Kind(models.TextChoices):
        DISCOVERY = "discovery", "Discovery"
        SEQUENCE = "sequence", "Sequence"

    class SendWindow(models.TextChoices):
        ANY = "any", "Any time"
        MESSAGE_HOUR = "message_hour", "Last hour"

    name = models.CharField(max_length=200, unique=True)
    users = models.ManyToManyField(User, blank=True, related_name="campaigns")
    product_docs = models.TextField(blank=True)
    campaign_objective = models.TextField(blank=True)
    booking_link = models.URLField(max_length=500, blank=True)
    seed_public_ids = models.JSONField(default=list, blank=True)
    model_blob = models.BinaryField(null=True, blank=True)
    kind = models.CharField(max_length=20, choices=Kind.choices, default=Kind.DISCOVERY)
    sequence_file = models.CharField(max_length=200, blank=True, default="")
    daily_message_limit = models.PositiveIntegerField(null=True, blank=True)
    send_window = models.CharField(
        max_length=20, choices=SendWindow.choices, default=SendWindow.ANY,
    )

    def __str__(self):
        return self.name

    class Meta:
        app_label = "linkedin"


class LinkedInProfile(models.Model):
    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name="linkedin_profile",
    )
    self_lead = models.ForeignKey(
        "crm.Lead",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    linkedin_username = models.CharField(max_length=200)
    linkedin_password = models.CharField(max_length=200)
    subscribe_newsletter = models.BooleanField(default=True)
    active = models.BooleanField(default=True)
    connect_daily_limit = models.PositiveIntegerField(default=25)
    connect_weekly_limit = models.PositiveIntegerField(default=175)
    follow_up_daily_limit = models.PositiveIntegerField(default=120)
    legal_accepted = models.BooleanField(default=False)
    cookie_data = models.JSONField(null=True, blank=True)
    newsletter_processed = models.BooleanField(default=False)
    # Datetime this profile's daily connect window opened. Persisted so a
    # daemon restart on the same UTC day reuses the window instead of
    # opening a second connect batch.
    connect_window_anchor = models.DateTimeField(null=True, blank=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._exhausted: dict[str, date] = {}
        # Consecutive browser failures during connect attempts in this
        # process. Two in a row mean the UI flow itself broke, not the lead.
        self._connect_ui_failures = 0

    def can_execute(self, action_type: str, campaign=None) -> bool:
        """Check if the action is allowed under daily/weekly rate limits.

        *campaign* adds an optional per-campaign daily cap
        (``Campaign.daily_message_limit``) on top of the account-wide limit.
        """
        # Reset exhaustion flag on a new day
        exhausted_date = self._exhausted.get(action_type)
        if exhausted_date is not None and exhausted_date != date.today():
            del self._exhausted[action_type]
        if action_type in self._exhausted:
            return False

        daily_field, weekly_field = _RATE_LIMIT_FIELDS[action_type]

        self.refresh_from_db(fields=[daily_field] + ([weekly_field] if weekly_field else []))

        daily_limit = getattr(self, daily_field)
        if daily_limit is not None and self._daily_count(action_type) >= daily_limit:
            return False

        if weekly_field:
            weekly_limit = getattr(self, weekly_field)
            if weekly_limit is not None and self._weekly_count(action_type) >= weekly_limit:
                return False

        if campaign is not None and campaign.daily_message_limit is not None:
            if self._campaign_daily_count(action_type, campaign) >= campaign.daily_message_limit:
                return False

        return True

    def remaining_quota(self, action_type: str, campaign=None) -> int:
        """Remaining daily allowance for *action_type* (0 when exhausted)."""
        daily_field, _ = _RATE_LIMIT_FIELDS[action_type]
        self.refresh_from_db(fields=[daily_field])
        limit = getattr(self, daily_field)
        if limit is None:
            remaining = 10**9
        else:
            remaining = max(limit - self._daily_count(action_type), 0)
        if campaign is not None and campaign.daily_message_limit is not None:
            remaining = min(
                remaining,
                max(
                    campaign.daily_message_limit
                    - self._campaign_daily_count(action_type, campaign),
                    0,
                ),
            )
        return remaining

    def record_action(self, action_type: str, campaign: Campaign) -> None:
        """Persist a rate-limited action."""
        ActionLog.objects.create(
            linkedin_profile=self, campaign=campaign, action_type=action_type,
        )

    def mark_exhausted(self, action_type: str, reason: str = "Rate limit") -> None:
        """Mark the action type as externally exhausted for today."""
        self._exhausted[action_type] = date.today()
        logger.warning("%s: %s externally exhausted for today", reason, action_type)

    def note_connect_ui_failure(self) -> int:
        """Count a consecutive browser failure during a connect attempt."""
        self._connect_ui_failures += 1
        return self._connect_ui_failures

    def reset_connect_ui_failures(self) -> None:
        """Clear the consecutive-failure counter after a healthy flow."""
        self._connect_ui_failures = 0

    def _daily_count(self, action_type: str) -> int:
        today_start = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
        return ActionLog.objects.filter(
            linkedin_profile=self, action_type=action_type,
            created_at__gte=today_start,
        ).count()

    def _campaign_daily_count(self, action_type: str, campaign) -> int:
        today_start = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
        return ActionLog.objects.filter(
            linkedin_profile=self, campaign=campaign, action_type=action_type,
            created_at__gte=today_start,
        ).count()

    def _weekly_count(self, action_type: str) -> int:
        now = timezone.now()
        monday = (now - timedelta(days=now.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0,
        )
        return ActionLog.objects.filter(
            linkedin_profile=self, action_type=action_type,
            created_at__gte=monday,
        ).count()

    def __str__(self):
        return f"{self.user.username} ({self.linkedin_username})"

    class Meta:
        app_label = "linkedin"


class SearchKeyword(models.Model):
    campaign = models.ForeignKey(
        Campaign,
        on_delete=models.CASCADE,
        related_name="search_keywords",
    )
    keyword = models.CharField(max_length=500)
    used = models.BooleanField(default=False)
    used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        app_label = "linkedin"
        unique_together = [("campaign", "keyword")]

    def __str__(self):
        return self.keyword


class ActionLog(models.Model):
    class ActionType(models.TextChoices):
        CONNECT = "connect", "Connect"
        FOLLOW_UP = "follow_up", "Follow Up"

    linkedin_profile = models.ForeignKey(
        LinkedInProfile,
        on_delete=models.CASCADE,
        related_name="action_logs",
    )
    campaign = models.ForeignKey(
        Campaign,
        on_delete=models.CASCADE,
        related_name="action_logs",
    )
    action_type = models.CharField(max_length=20, choices=ActionType.choices)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = "linkedin"
        indexes = [
            models.Index(fields=["linkedin_profile", "action_type", "created_at"]),
        ]

    def __str__(self):
        return f"{self.action_type} by {self.linkedin_profile} at {self.created_at}"


class TaskQuerySet(models.QuerySet):
    def pending(self):
        return self.filter(status=Task.Status.PENDING).order_by(
            "-priority", "scheduled_at",
        )

    def claim_next(self) -> "Task | None":
        return self.pending().filter(scheduled_at__lte=timezone.now()).first()

    def seconds_to_next(self) -> float | None:
        """Seconds until the next pending task, or None if queue is empty."""
        # Claim order is priority-first, but sleeping must respect the earliest
        # due row: a lower-priority task can become due before a high-priority
        # one and would otherwise be skipped until the higher one is ready.
        next_task = (
            self.filter(status=Task.Status.PENDING)
            .order_by("scheduled_at")
            .only("scheduled_at")
            .first()
        )
        if next_task is None:
            return None
        return max((next_task.scheduled_at - timezone.now()).total_seconds(), 0)


class Task(models.Model):
    class TaskType(models.TextChoices):
        CONNECT = "connect"
        CHECK_PENDING = "check_pending"
        FOLLOW_UP = "follow_up"
        SEND_INTRO = "send_intro"
        CATCHUP_SCAN = "catchup_scan"
        SEND_CATCHUP = "send_catchup"

    class Status(models.TextChoices):
        PENDING = "pending"
        RUNNING = "running"
        COMPLETED = "completed"
        FAILED = "failed"

    task_type = models.CharField(max_length=20, choices=TaskType.choices)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    # Higher wins among tasks that are due at the same moment. The daily order
    # is Catch Up (50/40) → connect (30) → check_pending (20) → messages (10).
    priority = models.PositiveSmallIntegerField(default=10)
    scheduled_at = models.DateTimeField()
    payload = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    objects = TaskQuerySet.as_manager()

    class Meta:
        app_label = "linkedin"
        indexes = [
            models.Index(fields=["status", "priority", "scheduled_at"]),
        ]

    def __str__(self):
        return f"{self.task_type} [{self.status}] scheduled={self.scheduled_at}"

    def mark_running(self):
        self.status = self.Status.RUNNING
        self.started_at = timezone.now()
        self.save(update_fields=["status", "started_at"])

    def mark_completed(self):
        self.status = self.Status.COMPLETED
        self.completed_at = timezone.now()
        self.save(update_fields=["status", "completed_at"])

    def mark_failed(self):
        self.status = self.Status.FAILED
        self.save(update_fields=["status"])


class DraftedCatchUp(models.Model):
    """A pre-filled LinkedIn Catch Up message awaiting send."""

    class Status(models.TextChoices):
        PENDING = "pending"
        SENT = "sent"
        SKIPPED = "skipped"
        FAILED = "failed"

    profile_url = models.URLField(max_length=500, unique=True)
    name = models.CharField(max_length=200)
    event_type = models.CharField(max_length=100)
    draft_text = models.TextField()
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.PENDING,
    )
    attempts = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        app_label = "linkedin"

    def __str__(self):
        return f"CatchUp draft: {self.name} ({self.event_type})"