import json
from datetime import datetime, time
from decimal import Decimal
from itertools import pairwise

from django.db import transaction

from .models import ScheduleImport, Shift, ShiftEntry, ShiftSegment
from .parsers import decimal_hours, minutes_as_hours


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


def format_time(time_obj: time) -> str:
    hour = time_obj.hour % 12 or 12
    period = "AM" if time_obj.hour < 12 else "PM"
    return f"{hour}:{time_obj.minute:02d} {period}"


def import_schedule_json(user, json_data_or_string, *, raw_text=None):
    """Ingests Kronos schedule data (either as a dict or JSON string),

    logs the import history, deactivates older overlapping shifts,
    and creates new active shift and segment records.
    """
    if isinstance(json_data_or_string, str):
        data = json.loads(json_data_or_string)
        raw_text_storage = json_data_or_string if raw_text is None else raw_text
    else:
        data = json_data_or_string
        raw_text_storage = json.dumps(data, indent=2) if raw_text is None else raw_text

    if not isinstance(data, dict):
        raise TypeError("Schedule data must be a JSON object.")

    schedule_period = data.get("schedule_period", "")
    if not isinstance(schedule_period, str):
        raise TypeError("Schedule period must be a string.")

    import_record = ScheduleImport(
        uploaded_by=user,
        raw_text=raw_text_storage,
        schedule_period=schedule_period,
    )
    import_record.clean()

    shifts_list = data.get("shifts", [])
    if not isinstance(shifts_list, list):
        raise TypeError("Schedule shifts must be a list.")

    prepared_shifts = []
    for shift_item in shifts_list:
        if not isinstance(shift_item, dict):
            raise TypeError("Each shift must be a JSON object.")

        shift_date = datetime.strptime(shift_item["date"], "%Y-%m-%d").date()
        segments = shift_item["segments"]
        if not isinstance(segments, list):
            raise TypeError("Shift segments must be a list.")

        prepared_segments = []
        for segment in segments:
            if not isinstance(segment, dict):
                raise TypeError("Each segment must be a JSON object.")
            try:
                segment_type = ShiftSegment.SegmentType(segment["type"])
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError("Invalid shift segment type.") from error

            try:
                start_time = parse_time_str(segment["start"])
                end_time = parse_time_str(segment["end"])
            except (AttributeError, KeyError, ValueError) as error:
                raise ValueError("Invalid shift segment time.") from error

            prepared_segment = ShiftSegment(
                segment_type=segment_type,
                start_time=start_time,
                end_time=end_time,
                crosses_midnight=start_time > end_time,
                hours=decimal_hours(segment["hours"]),
            )
            prepared_segment.clean()
            prepared_segments.append(prepared_segment)

        prepared_shifts.append(
            {
                "date": shift_date,
                "day_of_week": shift_item["day_of_week"],
                "total_hours": decimal_hours(shift_item["total_hours"]),
                "segments": prepared_segments,
            }
        )

    with transaction.atomic():
        import_record.save()
        incoming_dates = [shift["date"] for shift in prepared_shifts]
        Shift.objects.filter(
            schedule_import__uploaded_by=user,
            date__in=incoming_dates,
            is_active=True,
        ).update(is_active=False)

        for shift_data in prepared_shifts:
            shift = Shift.objects.create(
                schedule_import=import_record,
                date=shift_data["date"],
                day_of_week=shift_data["day_of_week"],
                total_hours=shift_data["total_hours"],
                is_active=True,
            )

            for segment in shift_data["segments"]:
                segment.shift = shift
                segment.save()

            segments = shift_data["segments"]
            breaks = [
                segment
                for segment in segments
                if segment.segment_type == ShiftSegment.SegmentType.BREAK
            ]
            break_hours = sum(
                (segment.hours for segment in breaks),
                Decimal("0.00"),
            )
            overall_time = (
                f"{format_time(segments[0].start_time)} - "
                f"{format_time(segments[-1].end_time)}"
                if segments
                else ""
            )
            break_time = (
                f"{format_time(breaks[0].start_time)} - "
                f"{format_time(breaks[0].end_time)}"
                if breaks
                else ""
            )
            segment_summaries = [
                f"{format_time(segment.start_time)} - "
                f"{format_time(segment.end_time)} [{segment.hours:.2f}]"
                for segment in segments
            ]
            save_shift_entry(
                user,
                shift_data["date"],
                is_off=not segments,
                gross_hours=shift_data["total_hours"],
                break_hours=break_hours,
                worked_minutes=None,
                overall_time=overall_time,
                break_time=break_time,
                segments=segment_summaries,
            )

    return import_record
