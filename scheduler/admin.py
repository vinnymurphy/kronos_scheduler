from django.contrib import admin

from .models import (
    ScheduleImport,
    Shift,
    ShiftEntry,
    ShiftSegment,
    SwimMeet,
    SwimPractice,
    WorkweekPreference,
)

admin.site.register(
    [
        ScheduleImport,
        Shift,
        ShiftEntry,
        ShiftSegment,
        SwimMeet,
        SwimPractice,
        WorkweekPreference,
    ]
)
