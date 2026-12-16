from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models


class ScheduleImport(models.Model):
    """Tracks every raw upload or paste from Kronos to maintain schedule history."""

    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="schedule_imports",
    )
    raw_text = models.TextField(help_text="Raw Kronos text or JSON pasted.")
    schedule_period = models.CharField(max_length=100, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at",)
        constraints = (
            models.CheckConstraint(
                condition=models.Q(raw_text__regex=r".*\S.*"),
                name="schedule_import_raw_text_not_blank",
            ),
        )

    def clean(self):
        super().clean()
        if not isinstance(self.raw_text, str) or not self.raw_text.strip():
            raise ValidationError({"raw_text": "Raw schedule text cannot be empty."})

    def __str__(self):
        return f"Import by {self.uploaded_by} on {self.created_at:%Y-%m-%d %H:%M}"


class Shift(models.Model):
    """Normalized shift data parsed from a Kronos schedule import."""

    schedule_import = models.ForeignKey(
        ScheduleImport,
        on_delete=models.CASCADE,
        related_name="shifts",
    )
    date = models.DateField(db_index=True)
    day_of_week = models.CharField(max_length=20, blank=True, default="")
    total_hours = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    is_active = models.BooleanField(
        default=True,
        help_text="False if a newer schedule upload has overridden this date's schedule.",
    )

    class Meta:
        ordering = ("date",)
        constraints = (
            models.UniqueConstraint(
                fields=("schedule_import", "date"),
                name="unique_schedule_import_date",
            ),
        )

    def clean(self):
        super().clean()
        if not self.day_of_week and self.date:
            self.day_of_week = self.date.strftime("%A")

    def __str__(self):
        return f"{self.date} ({self.total_hours} hrs)"


class ShiftSegment(models.Model):
    """A single work or break block inside a shift."""

    class SegmentType(models.TextChoices):
        WORK = "work", "Work"
        BREAK = "break", "Break"

    shift = models.ForeignKey(Shift, on_delete=models.CASCADE, related_name="segments")
    segment_type = models.CharField(
        max_length=10,
        choices=SegmentType,
    )
    start_time = models.TimeField()
    end_time = models.TimeField()
    crosses_midnight = models.BooleanField(default=False)
    hours = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        default=Decimal("0.00"),
    )

    class Meta:
        constraints = (
            models.CheckConstraint(
                condition=(
                    models.Q(
                        crosses_midnight=False,
                        start_time__lt=models.F("end_time"),
                    )
                    | models.Q(
                        crosses_midnight=True,
                        start_time__gt=models.F("end_time"),
                    )
                ),
                name="shift_segment_valid_time_range",
            ),
            models.CheckConstraint(
                condition=models.Q(hours__gte=Decimal("0.00")),
                name="shift_segment_hours_non_negative",
            ),
        )

    def clean(self):
        super().clean()
        if self.start_time and self.end_time:
            if self.crosses_midnight:
                if self.start_time <= self.end_time:
                    raise ValidationError(
                        {
                            "end_time": (
                                "End time must be earlier than start time when "
                                "the segment crosses midnight."
                            )
                        }
                    )
            elif self.start_time >= self.end_time:
                raise ValidationError(
                    {
                        "end_time": (
                            "End time must be later than start time, or mark "
                            "the segment as crossing midnight."
                        )
                    }
                )
        if self.hours is not None and self.hours < Decimal("0.00"):
            raise ValidationError({"hours": "Segment hours cannot be negative."})

    def __str__(self):
        return f"{self.segment_type.capitalize()}: {self.start_time} - {self.end_time}"


class ShiftEntry(models.Model):
    """
    Employee daily schedule entry.

    Use `date` as the canonical field. The month/day_num/day_name/date_str values
    are provided as compatibility properties so existing code keeps working while
    we transition to a cleaner model.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="shift_entries",
    )

    # Canonical field
    date = models.DateField(db_index=True)

    # Structured data
    is_off = models.BooleanField(default=False)
    gross_hours = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    break_hours = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    worked_minutes = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Exact worked minutes for entries parsed from time ranges.",
    )

    overall_time = models.CharField(max_length=50, blank=True, null=True)
    break_time = models.CharField(max_length=50, blank=True, null=True)

    segments = models.JSONField(default=list, blank=True)

    approved = models.IntegerField(blank=True, null=True)
    in_progress = models.IntegerField(blank=True, null=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("user", "date"),
                name="unique_user_schedule_day",
            ),
            models.CheckConstraint(
                condition=models.Q(gross_hours__gte=Decimal("0.00")),
                name="shiftentry_gross_hours_non_negative",
            ),
            models.CheckConstraint(
                condition=models.Q(break_hours__gte=Decimal("0.00")),
                name="shiftentry_break_hours_non_negative",
            ),
        )
        ordering = ("date",)

    def clean(self):
        super().clean()
        if self.gross_hours < Decimal("0.00"):
            raise ValidationError({"gross_hours": "Gross hours cannot be negative."})
        if self.break_hours < Decimal("0.00"):
            raise ValidationError({"break_hours": "Break hours cannot be negative."})

    @property
    def month(self):
        return self.date.strftime("%B, %Y") if self.date else ""

    @property
    def day_num(self):
        return str(self.date.day) if self.date else ""

    @property
    def day_name(self):
        return self.date.strftime("%A") if self.date else ""

    @property
    def date_str(self):
        return self.date.strftime("%A, %B %d, %Y") if self.date else ""

    @property
    def schedule_date(self):
        return self.date

    def __str__(self):
        status = "Off" if self.is_off else f"{self.gross_hours} hrs"
        return f"{self.date} ({status})"


class SwimPractice(models.Model):
    class PracticeType(models.TextChoices):
        SWIM = "swim", "Swim"
        DRYLAND = "dryland", "Dryland"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="swim_practices",
    )
    date = models.DateField(db_index=True)
    title = models.CharField(max_length=100, default="Swim practice")
    practice_type = models.CharField(
        max_length=10,
        choices=PracticeType,
        default=PracticeType.SWIM,
    )
    start_time = models.TimeField()
    end_time = models.TimeField()
    location = models.CharField(max_length=200, blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ("date", "start_time")
        constraints = (
            models.CheckConstraint(
                condition=models.Q(start_time__lt=models.F("end_time")),
                name="swim_practice_start_before_end",
            ),
        )

    def clean(self):
        super().clean()
        if self.start_time and self.end_time and self.start_time >= self.end_time:
            raise ValidationError(
                {"end_time": "End time must be later than start time."}
            )

    @property
    def practice_type_label(self):
        for value, label in self.PracticeType.choices:
            if value == self.practice_type:
                return label
        return self.practice_type

    def __str__(self):
        return f"{self.title} on {self.date}"


class SwimMeet(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="swim_meets",
    )
    date = models.DateField(db_index=True)
    title = models.CharField(max_length=100, default="Swim meet")
    start_time = models.TimeField()
    end_time = models.TimeField()
    location = models.CharField(max_length=200, blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ("date", "start_time")
        constraints = (
            models.CheckConstraint(
                condition=models.Q(start_time__lt=models.F("end_time")),
                name="swim_meet_start_before_end",
            ),
        )

    def clean(self):
        super().clean()
        if self.start_time and self.end_time and self.start_time >= self.end_time:
            raise ValidationError(
                {"end_time": "End time must be later than start time."}
            )

    def __str__(self):
        return f"{self.title} on {self.date}"


class WorkweekPreference(models.Model):
    class WeekStart(models.TextChoices):
        SUNDAY = "sunday", "Sunday"
        MONDAY = "monday", "Monday"
        SATURDAY = "saturday", "Saturday"

    SUNDAY = WeekStart.SUNDAY
    MONDAY = WeekStart.MONDAY
    SATURDAY = WeekStart.SATURDAY
    WEEK_START_CHOICES = WeekStart.choices

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="workweek_preference",
    )
    week_start = models.CharField(
        max_length=8,
        choices=WEEK_START_CHOICES,
        default=SUNDAY,
    )

    def __str__(self):
        return f"{self.user}: {dict(self.WEEK_START_CHOICES)[self.week_start]} workweek"
