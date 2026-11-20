import json
from datetime import datetime, time
from decimal import Decimal
from itertools import pairwise

from django.db import transaction

from .models import ScheduleImport, Shift, ShiftEntry, ShiftSegment
from .parsers import minutes_as_hours


def save_shift_entry(user, shift_date, *, is_off=False, **defaults):
    return ShiftEntry.objects.update_or_create(
        user=user,
        date=shift_date,
        defaults={"is_off": is_off, **defaults},
    )


def save_api_shift(user, shift_date, shift_data):
    return save_shift_entry(
        user,
        shift_date,
        is_off=shift_data.get("isOff", False),
        overall_time=shift_data.get("overallTime", ""),
        gross_hours=shift_data.get("grossHours", 0),
        break_time=shift_data.get("breakTime", ""),
        break_hours=shift_data.get("breakHours", 0),
        worked_minutes=None,
        segments=shift_data.get("segments", []),
        approved=shift_data.get("approved"),
        in_progress=shift_data.get("inProgress"),
    )


def save_pasted_shift(user, shift_data):
    segments = shift_data["segments"]
    if not segments:
        raise ValueError("Each workday must include at least one work interval.")

    first_segment = segments[0]
    last_segment = segments[-1]
    gross_minutes = last_segment["end_minute"] - first_segment["start_minute"]
    break_ranges = [
        (
            previous["end"],
            current["start"],
            current["start_minute"] - previous["end_minute"],
        )
        for previous, current in pairwise(segments)
    ]
    segment_summaries = []
    for index, segment in enumerate(segments):
        segment_summaries.append(
            f"{segment['start']} - {segment['end']} "
            f"[{minutes_as_hours(segment['minutes']):.2f}]"
        )
        if index < len(break_ranges):
            break_start, break_end, duration = break_ranges[index]
            segment_summaries.append(
                f"{break_start} - {break_end} [{minutes_as_hours(duration):.2f}] Break"
            )

    return save_shift_entry(
        user,
        shift_data["date"],
        is_off=False,
        gross_hours=minutes_as_hours(gross_minutes),
        break_hours=minutes_as_hours(shift_data["break_minutes"]),
        worked_minutes=shift_data["total_minutes"],
        overall_time="; ".join(
            f"{segment['start']} - {segment['end']}" for segment in segments
        ),
        break_time="; ".join(f"{start} - {end}" for start, end, _ in break_ranges),
        segments=segment_summaries,
    )


def parse_time_str(time_str: str) -> time:
    """Converts strings like '08:00 AM' or '02:30 PM' into a
    datetime.time object."""
    return datetime.strptime(time_str.strip(), "%I:%M %p").time()


@transaction.atomic
def import_schedule_json(user, json_data_or_string, *, raw_text=None):
    """Ingests Kronos schedule data (either as a dict or JSON string),

    logs the import history, deactivates older overlapping shifts,
    and creates new active shift and segment records.
    """
    if isinstance(json_data_or_string, str):
        data = json.loads(json_data_or_string)
        raw_text_storage = raw_text or json_data_or_string
    else:
        data = json_data_or_string
        raw_text_storage = raw_text or json.dumps(data, indent=2)

    schedule_period = data.get("schedule_period", "")

    # 1. Create the immutable import audit log
    import_record = ScheduleImport.objects.create(
        uploaded_by=user,
        raw_text=raw_text_storage,
        schedule_period=schedule_period,
    )

    shifts_list = data.get("shifts", [])
    incoming_dates = []

    # Validate and extract dates first
    for shift_item in shifts_list:
        date_obj = datetime.strptime(shift_item["date"], "%Y-%m-%d").date()
        incoming_dates.append(date_obj)

    # 2. Version Control: Deactivate any existing active shifts for
    # these dates
    # This ensures your active calendar view only shows the latest
    # updated schedule while past uploads remain saved in
    # ScheduleImport for audit history.
    Shift.objects.filter(
        schedule_import__uploaded_by=user,
        date__in=incoming_dates,
        is_active=True,
    ).update(is_active=False)

    # 3. Create the new active shifts and child segments
    for shift_item in shifts_list:
        shift_date = datetime.strptime(shift_item["date"], "%Y-%m-%d").date()

        shift = Shift.objects.create(
            schedule_import=import_record,
            date=shift_date,
            day_of_week=shift_item["day_of_week"],
            total_hours=Decimal(str(shift_item["total_hours"])),
            is_active=True,
        )

        for seg in shift_item["segments"]:
            ShiftSegment.objects.create(
                shift=shift,
                segment_type=seg["type"],
                start_time=parse_time_str(seg["start"]),
                end_time=parse_time_str(seg["end"]),
                hours=Decimal(str(seg["hours"])),
            )

        segments = shift_item["segments"]
        breaks = [segment for segment in segments if segment["type"] == "break"]
        break_hours = sum(
            (Decimal(str(segment["hours"])) for segment in breaks),
            Decimal("0.00"),
        )
        overall_time = (
            f"{segments[0]['start']} - {segments[-1]['end']}" if segments else ""
        )
        break_time = f"{breaks[0]['start']} - {breaks[0]['end']}" if breaks else ""
        segment_summaries = [
            f"{segment['start']} - {segment['end']} "
            f"[{Decimal(str(segment['hours'])):.2f}]"
            for segment in segments
        ]
        save_shift_entry(
            user,
            shift_date,
            is_off=not segments,
            gross_hours=Decimal(str(shift_item["total_hours"])),
            break_hours=break_hours,
            worked_minutes=None,
            overall_time=overall_time,
            break_time=break_time,
            segments=segment_summaries,
        )

    return import_record
