import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib import admin
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, IntegrityError, transaction
from django.template.loader import render_to_string
from django.test import Client, RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone
from weasyprint import HTML as WeasyPrintHTML

from .forms import MAX_JSON_UPLOAD_SIZE
from .models import (
    ScheduleImport,
    Shift,
    ShiftEntry,
    ShiftSegment,
    SwimMeet,
    SwimPractice,
    WorkweekPreference,
)
from .parsers import parse_past_hours
from .services import import_schedule_json
from .views import (
    CALENDAR_HEADER_HEIGHT_INCHES,
    CALENDAR_PAGE_HEIGHT_INCHES,
    build_calendar_weeks,
    filter_schedule_shifts,
    get_calendar_date_range,
    get_schedule_export_filters,
    parse_shift_date,
)

PAST_HOURS_SAMPLE = (
    "11/1 7:55 am - 12:15 pm\n"
    "11/2 9:54 am - 2:06 pm\n"
    "11/3 9:57 - 2:41pm and 3:40-4:56 pm\n"
    "11/4 9:53 - 3:02 pm and 3:29-4:59 pm\n"
    "11/5 5:54-9:43pm"
)


class AdminRegistrationTests(SimpleTestCase):
    def test_scheduler_models_are_registered_with_admin(self):
        models = (
            ScheduleImport,
            Shift,
            ShiftEntry,
            ShiftSegment,
            SwimMeet,
            SwimPractice,
            WorkweekPreference,
        )
        for model in models:
            with self.subTest(model=model.__name__):
                self.assertIn(model, admin.site._registry)


class ModelValidationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="model-validator")

    def test_shift_segment_clean_accepts_explicit_overnight_range(self):
        segment = ShiftSegment(
            segment_type=ShiftSegment.SegmentType.WORK,
            start_time="22:00",
            end_time="02:00",
            crosses_midnight=True,
            hours=Decimal("4.00"),
        )

        segment.clean()

        self.assertTrue(segment.crosses_midnight)

    def test_shift_segment_clean_rejects_mismatched_time_range(self):
        cases = (
            (
                ShiftSegment(
                    segment_type=ShiftSegment.SegmentType.WORK,
                    start_time="22:00",
                    end_time="02:00",
                    crosses_midnight=False,
                    hours=Decimal("4.00"),
                ),
                "End time must be later",
            ),
            (
                ShiftSegment(
                    segment_type=ShiftSegment.SegmentType.WORK,
                    start_time="22:00",
                    end_time="22:00",
                    crosses_midnight=True,
                    hours=Decimal("0.00"),
                ),
                "End time must be earlier",
            ),
        )
        for segment, message in cases:
            with (
                self.subTest(message=message),
                self.assertRaisesMessage(ValidationError, message),
            ):
                segment.clean()

    def test_shift_segment_database_constraint_matches_clean_validation(self):
        shift = Shift.objects.create(
            schedule_import=ScheduleImport.objects.create(
                uploaded_by=self.user,
                raw_text="Schedule",
            ),
            date="2026-11-01",
        )
        with transaction.atomic(), self.assertRaises(IntegrityError):
            ShiftSegment.objects.create(
                shift=shift,
                segment_type=ShiftSegment.SegmentType.WORK,
                start_time="22:00",
                end_time="02:00",
                crosses_midnight=False,
                hours=Decimal("4.00"),
            )

    def test_schedule_import_clean_rejects_blank_raw_text(self):
        import_record = ScheduleImport(
            uploaded_by=self.user,
            raw_text=" \n ",
        )

        with self.assertRaisesMessage(
            ValidationError, "Raw schedule text cannot be empty."
        ):
            import_record.clean()

    def test_date_fields_are_indexed_and_choices_are_text_choices(self):
        self.assertTrue(Shift._meta.get_field("date").db_index)
        self.assertTrue(ShiftEntry._meta.get_field("date").db_index)
        self.assertTrue(SwimPractice._meta.get_field("date").db_index)
        self.assertEqual(
            SwimPractice.PracticeType.choices,
            [("swim", "Swim"), ("dryland", "Dryland")],
        )
        self.assertEqual(ShiftSegment.SegmentType.WORK, "work")
        self.assertEqual(WorkweekPreference.WeekStart.MONDAY, "monday")


class ScheduleImportServiceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="import-validator")

    def test_import_marks_overnight_segments_explicitly(self):
        import_record = import_schedule_json(
            self.user,
            {
                "schedule_period": "November, 2026",
                "shifts": [
                    {
                        "date": "2026-11-01",
                        "day_of_week": "Sunday",
                        "total_hours": "4.00",
                        "segments": [
                            {
                                "type": "work",
                                "start": "10:00 PM",
                                "end": "2:00 AM",
                                "hours": "4.00",
                            }
                        ],
                    }
                ],
            },
        )

        segment = import_record.shifts.get().segments.get()
        self.assertTrue(segment.crosses_midnight)

    def test_import_rejects_blank_raw_text_before_creating_records(self):
        with self.assertRaisesMessage(
            ValidationError, "Raw schedule text cannot be empty."
        ):
            import_schedule_json(
                self.user,
                {"schedule_period": "November, 2026", "shifts": []},
                raw_text=" ",
            )

        self.assertFalse(ScheduleImport.objects.exists())

    @patch("scheduler.services.save_shift_entry", side_effect=DatabaseError("failed"))
    def test_import_rolls_back_all_database_writes(self, save_entry):
        with self.assertRaisesMessage(DatabaseError, "failed"):
            import_schedule_json(
                self.user,
                {
                    "schedule_period": "November, 2026",
                    "shifts": [
                        {
                            "date": "2026-11-01",
                            "day_of_week": "Sunday",
                            "total_hours": "4.00",
                            "segments": [],
                        }
                    ],
                },
            )

        self.assertFalse(ScheduleImport.objects.exists())
        self.assertFalse(Shift.objects.exists())
        save_entry.assert_called_once()


class ShiftDateParsingTests(SimpleTestCase):
    def test_parses_iso_date(self):
        self.assertEqual(
            parse_shift_date({"date": "2026-10-26"}),
            date(2026, 10, 26),
        )

    def test_parses_month_and_day_fallback(self):
        self.assertEqual(
            parse_shift_date({"dayNum": "26", "month": "October, 2026"}),
            date(2026, 10, 26),
        )

    def test_fallback_requires_month_and_day(self):
        with self.assertRaisesMessage(
            ValueError, "Each shift must include a date or month and dayNum."
        ):
            parse_shift_date({"month": "October, 2026"})


class CalendarWeeksTests(SimpleTestCase):
    def test_calendar_boundaries_follow_week_start_preference(self):
        test_cases = (
            (
                WorkweekPreference.SUNDAY,
                date(2026, 11, 1),
                date(2026, 11, 7),
            ),
            (
                WorkweekPreference.MONDAY,
                date(2026, 11, 2),
                date(2026, 11, 8),
            ),
            (
                WorkweekPreference.SATURDAY,
                date(2026, 10, 31),
                date(2026, 11, 6),
            ),
        )
        for week_start, expected_start, expected_end in test_cases:
            with self.subTest(week_start=week_start):
                weeks = build_calendar_weeks(
                    [],
                    date(2026, 11, 2),
                    date(2026, 11, 2),
                    week_start,
                )
                self.assertEqual(weeks[0][0]["date"], expected_start)
                self.assertEqual(weeks[-1][-1]["date"], expected_end)

    def test_calendar_range_end_completes_the_month_page(self):
        cases = (
            (WorkweekPreference.SUNDAY, date(2027, 1, 2)),
            (WorkweekPreference.MONDAY, date(2027, 1, 3)),
            (WorkweekPreference.SATURDAY, date(2027, 1, 1)),
        )
        for week_start, expected_end in cases:
            with self.subTest(week_start=week_start):
                _, calendar_end = get_calendar_date_range(
                    date(2026, 12, 1),
                    date(2026, 12, 31),
                    week_start,
                )
                self.assertEqual(calendar_end, expected_end)


class ScheduleExportFilterTests(SimpleTestCase):
    def setUp(self):
        self.request_factory = RequestFactory()

    def test_get_schedule_export_filters_parses_query_parameters(self):
        request = self.request_factory.get(
            "/export/",
            {
                "year": "2026",
                "start_date": "2026-11-01",
                "end_date": "2026-11-30",
                "month": "November, 2026",
                "status": "SCHEDULED",
                "sort": "ascending",
                "view": "calendar",
            },
        )

        self.assertEqual(
            get_schedule_export_filters(request),
            {
                "year": 2026,
                "start_date": date(2026, 11, 1),
                "end_date": date(2026, 11, 30),
                "month": "November, 2026",
                "status": "SCHEDULED",
                "sort_direction": "ascending",
                "view": "calendar",
                "calendar_week_start": None,
            },
        )

    def test_get_schedule_export_filters_rejects_invalid_values(self):
        cases = (
            ({"year": "not-a-year"}, "Invalid year."),
            ({"start_date": "11/1/2026"}, "Invalid start date. Use YYYY-MM-DD."),
            (
                {"start_date": "2026-11-30", "end_date": "2026-11-01"},
                "End date must be on or after start date.",
            ),
            ({"status": "INVALID"}, "Invalid schedule status."),
            ({"sort": "random"}, "Invalid sort direction."),
            ({"view": "calendar-grid"}, "Invalid schedule view."),
            ({"calendar_week_start": "friday"}, "Invalid calendar week start."),
        )
        for query, error in cases:
            with self.subTest(query=query):
                request = self.request_factory.get("/export/", query)
                with self.assertRaisesMessage(ValueError, error):
                    get_schedule_export_filters(request)

    def test_filter_schedule_shifts_filters_and_sorts(self):
        shifts = [
            SimpleNamespace(date=date(2026, 11, 3), is_off=False),
            SimpleNamespace(date=date(2026, 11, 2), is_off=False),
            SimpleNamespace(date=date(2026, 11, 4), is_off=True),
            SimpleNamespace(date=date(2026, 10, 31), is_off=False),
            SimpleNamespace(date=date(2026, 11, 5), is_off=False),
        ]

        filtered = filter_schedule_shifts(
            shifts,
            month="November, 2026",
            status="SCHEDULED",
            start_date=date(2026, 11, 1),
            end_date=date(2026, 11, 5),
            sort_direction="ascending",
        )

        self.assertEqual(
            [shift.date for shift in filtered],
            [date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 5)],
        )


class PastHoursTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="hours-scheduler")
        self.client.force_login(self.user)

    def test_parser_handles_inferred_meridiem_and_split_workdays(self):
        shifts = parse_past_hours(PAST_HOURS_SAMPLE, default_year=2026)

        self.assertEqual(len(shifts), 5)
        self.assertEqual(shifts[2]["segments"][0]["start"], "9:57 AM")
        self.assertEqual(shifts[2]["segments"][0]["end"], "2:41 PM")
        self.assertEqual(shifts[2]["segments"][1]["start"], "3:40 PM")
        self.assertEqual(shifts[4]["segments"][0]["start"], "5:54 PM")
        self.assertEqual(
            sum(shift["total_minutes"] for shift in shifts),
            25 * 60,
        )
        semicolon_split = parse_past_hours(
            "11/1 9:00am-10:00am;10:30am-11:00am",
            default_year=2026,
        )
        self.assertEqual(semicolon_split[0]["total_minutes"], 90)

    def test_parser_rejects_ambiguous_or_overlapping_ranges(self):
        with self.assertRaisesMessage(ValueError, "Specify AM or PM"):
            parse_past_hours("11/1 9:00 - 1:00", default_year=2026)
        with self.assertRaisesMessage(ValueError, "Overlapping work intervals"):
            parse_past_hours(
                "11/1 9:00 am - 12:00 pm and 11:30 am - 1:00 pm",
                default_year=2026,
            )

    def test_parser_handles_overnight_ranges_and_split_shifts(self):
        shift = parse_past_hours(
            "11/6 10:00 pm - 2:00 am and 3:00 am - 4:00 am",
            default_year=2026,
        )[0]

        self.assertEqual(shift["total_minutes"], 5 * 60)
        self.assertEqual(shift["break_minutes"], 60)
        self.assertEqual(
            [
                (segment["start_minute"], segment["end_minute"])
                for segment in shift["segments"]
            ],
            [(22 * 60, 26 * 60), (27 * 60, 28 * 60)],
        )
        inferred_end = parse_past_hours(
            "11/7 10:00 pm - 2:00",
            default_year=2026,
        )[0][
            "segments"
        ][0]
        self.assertEqual(inferred_end["end"], "2:00 AM")
        self.assertEqual(inferred_end["minutes"], 4 * 60)

    def test_parser_treats_gaps_between_ranges_as_breaks(self):
        cases = (
            ("11/1 9:00 am - 10:00 am", 60, 0),
            (
                (
                    "11/1 9:00 am - 10:00 am and 11:00 am - 12:00 pm "
                    "and 1:00 pm - 2:00 pm"
                ),
                180,
                120,
            ),
            ("11/1 9:00 am - 10:00 am and 10:00 am - 11:00 am", 120, 0),
            ("11/1 9:00 am - 10:00 am and 5:00 pm - 6:00 pm", 120, 420),
        )
        for raw_text, worked_minutes, break_minutes in cases:
            with self.subTest(raw_text=raw_text):
                shift = parse_past_hours(raw_text, default_year=2026)[0]
                self.assertEqual(shift["total_minutes"], worked_minutes)
                self.assertEqual(shift["break_minutes"], break_minutes)

    def test_parser_rejects_zero_duration_and_overnight_overlaps(self):
        with self.assertRaisesMessage(ValueError, "End time must be later"):
            parse_past_hours("11/1 9:00 am - 9:00 am", default_year=2026)
        with self.assertRaisesMessage(ValueError, "Overlapping work intervals"):
            parse_past_hours(
                "11/6 10:00 pm - 2:00 am and 1:00 am - 3:00 am",
                default_year=2026,
            )

    def test_pasting_overnight_hours_saves_positive_gross_and_break_time(self):
        response = self.client.post(
            reverse("schedule_list"),
            {
                "action": "parse_past_hours",
                "year": "2026",
                "past_hours": "11/6 10:00 pm - 2:00 am and 3:00 am - 4:00 am",
            },
        )

        self.assertRedirects(response, reverse("schedule_list"))
        entry = ShiftEntry.objects.get(user=self.user, date=date(2026, 11, 6))
        self.assertEqual(entry.gross_hours, Decimal("6.00"))
        self.assertEqual(entry.break_hours, Decimal("1.00"))
        self.assertEqual(entry.worked_minutes, 5 * 60)
        self.assertEqual(entry.break_time, "2:00 AM - 3:00 AM")

    @patch(
        "scheduler.views.parse_past_hours",
        return_value=[
            {
                "date": date(2026, 11, 6),
                "segments": [],
                "total_minutes": 0,
            }
        ],
    )
    def test_empty_parsed_segments_show_validation_error(self, parse_hours):
        response = self.client.post(
            reverse("schedule_list"),
            {
                "action": "parse_past_hours",
                "year": "2026",
                "past_hours": "11/6",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, "Each workday must include at least one work interval."
        )
        self.assertFalse(ShiftEntry.objects.filter(user=self.user).exists())
        parse_hours.assert_called_once()

    def test_pasting_past_hours_saves_calculated_work_and_break_time(self):
        response = self.client.post(
            reverse("schedule_list"),
            {
                "action": "parse_past_hours",
                "year": "2026",
                "past_hours": PAST_HOURS_SAMPLE,
            },
        )

        self.assertRedirects(response, reverse("schedule_list"))
        entries = list(ShiftEntry.objects.filter(user=self.user).order_by("date"))
        self.assertEqual(len(entries), 5)
        self.assertEqual(sum(entry.worked_minutes for entry in entries), 25 * 60)
        self.assertEqual(
            sum(
                (entry.gross_hours - entry.break_hours for entry in entries),
                Decimal("0.00"),
            ),
            Decimal("25.00"),
        )
        split_entry = entries[2]
        self.assertEqual(split_entry.gross_hours, Decimal("6.98"))
        self.assertEqual(split_entry.break_hours, Decimal("0.98"))
        self.assertEqual(split_entry.worked_minutes, 6 * 60)
        self.assertEqual(split_entry.break_time, "2:41 PM - 3:40 PM")
        self.assertEqual(
            split_entry.overall_time,
            "9:57 AM - 2:41 PM; 3:40 PM - 4:56 PM",
        )

        page = self.client.get(reverse("schedule_list"))
        self.assertContains(page, "Biweekly hours summary")
        self.assertContains(page, 'data-week-start="sunday"')
        self.assertContains(page, 'id="filter-end-date"')

    def test_invalid_pasted_hours_are_not_saved_and_input_is_preserved(self):
        invalid_input = "11/1 9:00 - 1:00"
        response = self.client.post(
            reverse("schedule_list"),
            {
                "action": "parse_past_hours",
                "year": "2026",
                "past_hours": invalid_input,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Specify AM or PM")
        self.assertContains(response, invalid_input)
        self.assertFalse(ShiftEntry.objects.filter(user=self.user).exists())

    def test_workweek_start_preference_is_saved_and_used_by_schedule_view(self):
        response = self.client.post(
            reverse("schedule_list"),
            {"action": "save_workweek_start", "week_start": "monday"},
        )

        self.assertRedirects(response, reverse("schedule_list"))
        self.assertEqual(
            WorkweekPreference.objects.get(user=self.user).week_start,
            WorkweekPreference.MONDAY,
        )
        self.assertContains(
            self.client.get(reverse("schedule_list")),
            'data-week-start="monday"',
        )

    def test_saturday_workweek_start_preference_is_supported(self):
        response = self.client.post(
            reverse("schedule_list"),
            {"action": "save_workweek_start", "week_start": "saturday"},
        )

        self.assertRedirects(response, reverse("schedule_list"))
        self.assertEqual(
            WorkweekPreference.objects.get(user=self.user).week_start,
            WorkweekPreference.SATURDAY,
        )
        self.assertContains(
            self.client.get(reverse("schedule_list")),
            'data-week-start="saturday"',
        )


class KronosTextUploadTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="scheduler")
        self.client.force_login(self.user)

    def test_importing_uploaded_json_file(self):
        uploaded_file = SimpleUploadedFile(
            "schedule.json",
            json.dumps({"schedule_period": "October, 2026", "shifts": []}).encode(),
            content_type="application/json",
        )

        response = self.client.post(
            reverse("schedule_upload"),
            {"json_file": uploaded_file},
        )

        self.assertRedirects(response, reverse("schedule_list"))
        import_record = ScheduleImport.objects.get(uploaded_by=self.user)
        self.assertEqual(import_record.schedule_period, "October, 2026")

    def test_upload_and_pasted_text_cannot_be_submitted_together(self):
        uploaded_file = SimpleUploadedFile(
            "schedule.json",
            b'{"schedule_period": "October, 2026", "shifts": []}',
            content_type="application/json",
        )

        response = self.client.post(
            reverse("schedule_upload"),
            {"json_file": uploaded_file, "raw_text": "November, 2026"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, "Submit a JSON file or pasted schedule, not both."
        )
        self.assertFalse(ScheduleImport.objects.exists())

    def test_uploaded_json_file_must_be_small_enough_and_have_json_extension(self):
        oversized_file = SimpleUploadedFile(
            "schedule.json",
            b" " * (MAX_JSON_UPLOAD_SIZE + 1),
            content_type="application/json",
        )
        response = self.client.post(
            reverse("schedule_upload"),
            {"json_file": oversized_file},
        )
        self.assertContains(response, "JSON files must be no larger than 5 MiB.")

        unsupported_file = SimpleUploadedFile(
            "schedule.txt",
            b"{}",
            content_type="application/json",
        )
        response = self.client.post(
            reverse("schedule_upload"),
            {"json_file": unsupported_file},
        )
        self.assertContains(response, "Upload a file with the .json extension.")
        self.assertFalse(ScheduleImport.objects.exists())

    def test_uploaded_json_reports_invalid_encoding_and_syntax(self):
        invalid_encoding = SimpleUploadedFile(
            "schedule.json",
            b"\xff",
            content_type="application/json",
        )
        response = self.client.post(
            reverse("schedule_upload"),
            {"json_file": invalid_encoding},
        )
        self.assertContains(response, "Uploaded JSON file must use UTF-8 encoding.")

        invalid_json = SimpleUploadedFile(
            "schedule.json",
            b"{",
            content_type="application/json",
        )
        response = self.client.post(
            reverse("schedule_upload"),
            {"json_file": invalid_json},
        )
        self.assertContains(response, "Invalid JSON file")
        self.assertFalse(ScheduleImport.objects.exists())

    @patch(
        "scheduler.views.import_schedule_json",
        side_effect=[
            DatabaseError("database unavailable"),
            ValueError("invalid shift date"),
        ],
    )
    def test_import_failures_are_reported_as_form_errors(self, import_schedule):
        raw_text = json.dumps({"schedule_period": "October, 2026", "shifts": []})
        for error_message in ("database unavailable", "invalid shift date"):
            with self.subTest(error=error_message):
                response = self.client.post(
                    reverse("schedule_upload"),
                    {"raw_text": raw_text},
                )
                self.assertEqual(response.status_code, 200)
                self.assertContains(
                    response, f"Unable to import schedule: {error_message}"
                )
        self.assertEqual(import_schedule.call_count, 2)

    def test_importing_raw_kronos_text_creates_shifts_and_segments(self):
        raw_text = (
            "October, 2026\n"
            "26 Monday\n"
            "10:00 AM - 5:00 PM [7.00]\n"
            "10:00 AM - 2:30 PM [4.50]\n"
            "2:30 PM - 3:30 PM [1.00] Break\n"
            "3:30 PM - 5:00 PM [1.50]\n"
            "27 Tuesday\n"
            "-\n"
            "Approved [38]\n"
        )

        response = self.client.post(
            reverse("schedule_upload"),
            {"raw_text": raw_text},
        )

        self.assertRedirects(response, reverse("schedule_list"))
        import_record = ScheduleImport.objects.get(uploaded_by=self.user)
        self.assertEqual(import_record.raw_text, raw_text)
        self.assertEqual(import_record.schedule_period, "October, 2026")

        shifts = list(
            Shift.objects.filter(schedule_import=import_record).order_by("date")
        )
        self.assertEqual(
            [shift.date.isoformat() for shift in shifts],
            ["2026-10-26", "2026-10-27"],
        )
        self.assertEqual(shifts[0].total_hours, 7)
        self.assertEqual(shifts[0].segments.count(), 3)
        self.assertEqual(
            list(shifts[0].segments.values_list("segment_type", flat=True)),
            ["work", "break", "work"],
        )
        self.assertEqual(shifts[1].total_hours, 0)
        self.assertFalse(shifts[1].segments.exists())

        visible_shift = ShiftEntry.objects.get(user=self.user, date="2026-10-26")
        self.assertEqual(visible_shift.overall_time, "10:00 AM - 5:00 PM")
        self.assertEqual(visible_shift.gross_hours, 7)
        self.assertEqual(visible_shift.break_time, "2:30 PM - 3:30 PM")
        self.assertEqual(visible_shift.break_hours, 1)
        self.assertEqual(
            visible_shift.segments,
            [
                "10:00 AM - 2:30 PM [4.50]",
                "2:30 PM - 3:30 PM [1.00]",
                "3:30 PM - 5:00 PM [1.50]",
            ],
        )
        self.assertTrue(
            ShiftEntry.objects.get(user=self.user, date="2026-10-27").is_off
        )

    def test_pasting_schedule_updates_existing_entries_only_for_that_user(self):
        date = datetime.strptime("09 November, 2026", "%d %B, %Y").date()
        ShiftEntry.objects.create(
            user=self.user,
            date=date,
            overall_time="Old shift",
            gross_hours=2,
            worked_minutes=120,
        )
        previous_import = ScheduleImport.objects.create(
            uploaded_by=self.user,
            raw_text="Previous schedule",
            schedule_period="November, 2026",
        )
        previous_shift = Shift.objects.create(
            schedule_import=previous_import,
            date=date,
            total_hours=2,
            is_active=True,
        )
        other_user = User.objects.create_user(username="another-scheduler")
        other_import = ScheduleImport.objects.create(
            uploaded_by=other_user,
            raw_text="Old schedule",
            schedule_period="November, 2026",
        )
        other_shift = Shift.objects.create(
            schedule_import=other_import,
            date=date,
            total_hours=2,
            is_active=True,
        )
        raw_text = (
            "November, 2026\n"
            "09 Monday\n"
            "-\n"
            "Approved [47]\n"
            "In Progress [1]\n"
            "3:00 PM - 9:00 PM [6.00]\n"
            "3:00 PM - 6:00 PM [3.00]\n"
            "6:00 PM - 6:30 PM [0.50] Break\n"
            "6:30 PM - 9:00 PM [2.50]\n"
        )

        response = self.client.post(
            reverse("schedule_upload"),
            {"raw_text": raw_text},
        )

        self.assertRedirects(response, reverse("schedule_list"))
        self.assertEqual(ShiftEntry.objects.filter(user=self.user).count(), 1)
        visible_shift = ShiftEntry.objects.get(user=self.user, date=date)
        self.assertEqual(visible_shift.overall_time, "3:00 PM - 9:00 PM")
        self.assertEqual(visible_shift.gross_hours, 6)
        self.assertEqual(visible_shift.break_time, "6:00 PM - 6:30 PM")
        self.assertEqual(visible_shift.break_hours, 0.5)
        self.assertIsNone(visible_shift.worked_minutes)
        previous_shift.refresh_from_db()
        self.assertFalse(previous_shift.is_active)
        other_shift.refresh_from_db()
        self.assertTrue(other_shift.is_active)

        response = self.client.get(reverse("schedule_list"))
        self.assertContains(response, "3:00 PM - 9:00 PM")

    def test_raw_text_before_first_month_header_uses_previous_month(self):
        raw_text = "31 Saturday\n-\nNovember, 2026\n01 Sunday\n-\n"

        response = self.client.post(reverse("schedule_upload"), {"raw_text": raw_text})

        self.assertRedirects(response, reverse("schedule_list"))
        dates = list(Shift.objects.order_by("date").values_list("date", flat=True))
        self.assertEqual(
            [shift_date.isoformat() for shift_date in dates],
            ["2026-10-31", "2026-11-01"],
        )
        self.assertEqual(
            ScheduleImport.objects.get(uploaded_by=self.user).schedule_period,
            "October, 2026 - November, 2026",
        )

    def test_importing_schedule_with_date_annotations_and_open_shifts(self):
        raw_text = (
            "November, 2026\n"
            "27 Friday\n"
            " ... Dates- Black Friday Weekend\n"
            "No Requests Off Allowed\n"
            "12:00 PM - 5:00 PM [5.00]\n"
            "28 Saturday\n"
            " ... Dates- Black Friday Weekend\n"
            "No Requests Off Allowed\n"
            "12:00 PM - 5:00 PM [5.00]\n"
            "Open Shift [7]\n"
            "29 Sunday\n"
            " ... Dates- Black Friday Weekend\n"
            "No Requests Off Allowed\n"
            "10:00 AM - 2:00 PM [4.00]\n"
            "Open Shift [5]\n"
            "30 Monday\n"
            "-\n"
            "Approved [21]\n"
            "In Progress [2]\n"
            "Open Shift [3]\n"
            "December, 2026\n"
            "01 Tuesday\n"
            "-\n"
            "Approved [33]\n"
            "In Progress [1]\n"
            "6:00 AM - 10:00 AM [4.00]\n"
            "Open Shift [6]\n"
            "02 Wednesday\n"
            "-\n"
            "Approved [32]\n"
            "In Progress [2]\n"
            "10:00 AM - 3:00 PM [5.00]\n"
            "Open Shift [8]\n"
            "03 Thursday\n"
        )

        response = self.client.post(
            reverse("schedule_upload"),
            {"raw_text": raw_text},
        )

        self.assertRedirects(response, reverse("schedule_list"))
        shifts = list(Shift.objects.order_by("date").values_list("date", "total_hours"))
        self.assertEqual(
            [(shift_date.isoformat(), float(hours)) for shift_date, hours in shifts],
            [
                ("2026-11-27", 5),
                ("2026-11-28", 5),
                ("2026-11-29", 4),
                ("2026-11-30", 0),
                ("2026-12-01", 4),
                ("2026-12-02", 5),
                ("2026-12-03", 0),
            ],
        )

    def test_invalid_raw_text_is_reported_without_creating_import(self):
        response = self.client.post(
            reverse("schedule_upload"),
            {"raw_text": "This is not a Kronos schedule"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No month and year header found")
        self.assertFalse(ScheduleImport.objects.exists())


class SaveShiftsApiTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="scheduler", password="test-pass")
        self.client.force_login(self.user)

    def test_saving_repeated_date_updates_existing_entry(self):
        shifts = [
            {
                "month": "October, 2026",
                "dateStr": "26 Monday",
                "dayNum": "26",
                "dayName": "Monday",
                "isOff": True,
                "overallTime": "",
                "grossHours": 0,
            },
            {
                "month": "October, 2026",
                "dateStr": "26 Monday",
                "dayNum": "26",
                "dayName": "Monday",
                "isOff": False,
                "overallTime": "10:00 AM - 2:00 PM",
                "grossHours": 4,
            },
        ]

        response = self.client.post(
            reverse("save_shifts_api"),
            data=json.dumps({"shifts": shifts}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["message"], "Successfully saved 1 shift records!"
        )
        self.assertEqual(ShiftEntry.objects.filter(user=self.user).count(), 1)
        entry = ShiftEntry.objects.get(user=self.user)
        self.assertEqual(entry.date.isoformat(), "2026-10-26")
        self.assertEqual(entry.overall_time, "10:00 AM - 2:00 PM")
        self.assertFalse(entry.is_off)

    def test_saving_shift_with_iso_date(self):
        ShiftEntry.objects.create(
            user=self.user,
            date="2026-11-02",
            gross_hours=4,
            worked_minutes=240,
        )
        response = self.client.post(
            reverse("save_shifts_api"),
            data=json.dumps(
                {
                    "shifts": [
                        {
                            "date": "2026-11-02",
                            "overallTime": "10:00 AM - 2:00 PM",
                            "grossHours": 4,
                        }
                    ]
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        entry = ShiftEntry.objects.get(user=self.user, date="2026-11-02")
        self.assertIsNone(entry.worked_minutes)

    def test_post_requires_csrf_token(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        url = reverse("save_shifts_api")
        payload = json.dumps({"shifts": []})

        response = client.post(url, data=payload, content_type="application/json")
        self.assertEqual(response.status_code, 403)

        client.get(reverse("kronos_parser"))
        csrf_token = client.cookies["csrftoken"].value
        response = client.post(
            url,
            data=payload,
            content_type="application/json",
            HTTP_X_CSRFTOKEN=csrf_token,
        )
        self.assertEqual(response.status_code, 200)

    def test_views_reject_unsupported_methods(self):
        cases = [
            ("schedule_upload", "PUT", {"GET", "POST"}),
            ("kronos_parser", "POST", {"GET", "HEAD"}),
            ("save_shifts_api", "GET", {"POST"}),
            ("schedule_list", "PUT", {"GET", "POST"}),
            ("schedule_export_pdf", "POST", {"GET", "HEAD"}),
        ]

        for view_name, method, allowed_methods in cases:
            with self.subTest(view=view_name, method=method):
                response = self.client.generic(method, reverse(view_name))
                self.assertEqual(response.status_code, 405)
                self.assertEqual(set(response["Allow"].split(", ")), allowed_methods)


class ScheduleListOrderingTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="scheduler", password="test-pass")
        self.client.force_login(self.user)

    @patch("scheduler.views.timezone.localdate", return_value=date(2026, 12, 10))
    def test_schedule_page_defaults_to_month_end_and_completes_week(self, localdate):
        response = self.client.get(reverse("schedule_list"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["selected_start_date"],
            date(2026, 12, 5),
        )
        self.assertEqual(
            response.context["selected_end_date"],
            date(2027, 1, 1),
        )
        self.assertContains(response, 'value="2027-01-01"')
        self.assertEqual(
            response.context["calendar_week_start"],
            WorkweekPreference.SATURDAY,
        )
        self.assertEqual(
            response.context["week_start"],
            WorkweekPreference.SUNDAY,
        )
        self.assertRegex(
            response.content.decode(),
            r'id="practice-form-collapse"\s+class="collapse"',
        )
        self.assertRegex(
            response.content.decode(),
            r'id="meet-form-collapse"\s+class="collapse"',
        )
        self.assertRegex(
            response.content.decode(),
            r'id="schedule-filters-collapse"\s+class="collapse"',
        )
        self.assertContains(response, 'data-bs-target="#practice-form-collapse"')
        self.assertContains(response, "let currentScheduleView = 'calendar'")
        self.assertContains(response, "function hasTimeConflict(rows)")
        self.assertContains(response, "calendar-day-time-conflict")
        self.assertContains(response, "Overlapping schedule times")
        page_html = response.content.decode()
        self.assertLess(
            page_html.index('id="calendar-view"'),
            page_html.index('id="practice-form-collapse"'),
        )
        self.assertIn(
            'id="table-view" class="card shadow-sm border-0 d-none"',
            page_html,
        )
        self.assertRegex(
            page_html,
            r'id="calendar-view"\s+class="card shadow-sm border-0"',
        )

    def test_schedule_list_is_bounded_to_selected_year(self):
        current_year = timezone.localdate().year
        current_date = date(current_year, 2, 1)
        previous_date = date(current_year - 1, 12, 1)
        ShiftEntry.objects.create(user=self.user, date=current_date)
        ShiftEntry.objects.create(user=self.user, date=previous_date)

        response = self.client.get(reverse("schedule_list"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["selected_year"], current_year)
        self.assertEqual(
            list(response.context["shifts"].values_list("date", flat=True)),
            [current_date],
        )
        self.assertEqual(
            response.context["unique_months"],
            [
                f"{datetime(current_year, month, 1).strftime('%B, %Y')}"
                for month in range(1, 13)
            ],
        )
        self.assertEqual(
            response.context["available_years"],
            [current_year, current_year - 1],
        )
        self.assertContains(response, 'id="filter-year"')
        self.assertContains(response, "exportUrl.searchParams.set('year', year)")

        response = self.client.get(
            reverse("schedule_list"),
            {"year": current_year - 1},
        )
        self.assertEqual(response.context["selected_year"], current_year - 1)
        self.assertEqual(
            list(response.context["shifts"].values_list("date", flat=True)),
            [previous_date],
        )

    def test_schedule_list_rejects_invalid_year_filter(self):
        response = self.client.get(reverse("schedule_list"), {"year": "not-a-year"})

        self.assertEqual(response.status_code, 400)

    def test_schedule_list_orders_latest_date_first_across_months(self):
        entries = [
            ("October, 2026", "30 Friday"),
            ("November, 2026", "02 Monday"),
            ("October, 2026", "31 Saturday"),
            ("November, 2026", "01 Sunday"),
        ]
        for month, date_str in entries:
            schedule_date = datetime.strptime(
                f"{date_str.split()[0]} {month}", "%d %B, %Y"
            ).date()
            ShiftEntry.objects.create(
                user=self.user,
                date=schedule_date,
                overall_time=(
                    "10:00 AM - 2:00 PM"
                    if schedule_date.isoformat() == "2026-11-02"
                    else ""
                ),
                gross_hours=4 if schedule_date.isoformat() == "2026-11-02" else 0,
            )

        response = self.client.get(reverse("schedule_list"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            list(response.context["shifts"].values_list("date", flat=True)),
            [
                datetime(2026, 11, 2).date(),
                datetime(2026, 11, 1).date(),
                datetime(2026, 10, 31).date(),
                datetime(2026, 10, 30).date(),
            ],
        )
        self.assertContains(response, 'id="filter-start-date"')
        self.assertContains(response, 'data-date="2026-11-02"')
        self.assertContains(response, 'id="calendar-view"')
        self.assertContains(response, 'id="calendar-view-button"')
        self.assertContains(response, 'data-overall-time="10:00 AM - 2:00 PM"')
        self.assertContains(response, "function renderCalendar()")
        self.assertContains(response, "if (row.dataset.status === 'OFF') return;")
        self.assertNotContains(response, "Off / None ·")
        self.assertContains(
            response,
            "selectedMonth.dataset.rangeEnd || dates[dates.length - 1]",
        )
        self.assertContains(response, "for (let date = start; date <= end;")
        self.assertContains(response, "container.appendChild(grid)")
        self.assertContains(
            response, "No scheduled dates from the selected start date."
        )
        self.assertContains(response, "function getWorkweekStartDay()")
        self.assertContains(response, "weekdays[(weekStartsOn + offset) % 7]")
        self.assertContains(response, "Monday, November 2, 2026")
        self.assertContains(
            response, 'id="date-column" class="py-3 ps-3" aria-sort="descending"'
        )
        self.assertContains(response, 'id="sort-date"')
        self.assertContains(response, "function toggleDateSort()")
        self.assertContains(response, "function updateExportLink()")
        self.assertContains(
            response, "exportUrl.searchParams.set('view', currentScheduleView)"
        )
        self.assertContains(response, "getAttribute('aria-sort')")
        self.assertContains(response, "earliest to latest")

    def test_swim_practices_share_calendar_without_replacing_work_shifts(self):
        practice_date = date(2026, 12, 3)
        ShiftEntry.objects.create(
            user=self.user,
            date=practice_date,
            overall_time="9:00 AM - 5:00 PM",
            gross_hours=8,
            break_hours=1,
        )

        response = self.client.post(
            reverse("schedule_list"),
            {
                "action": "save_swim_practice",
                "date": practice_date.isoformat(),
                "title": "Senior practice",
                "start_time": "18:00",
                "end_time": "19:30",
                "location": "North Pool",
                "notes": "Bring fins",
            },
        )

        self.assertRedirects(
            response,
            f"{reverse('schedule_list')}?year=2026&month=December%2C+2026",
        )
        self.assertEqual(ShiftEntry.objects.filter(user=self.user).count(), 1)
        practice = SwimPractice.objects.get(user=self.user, date=practice_date)
        self.assertEqual(practice.title, "Senior practice")

        response = self.client.get(
            reverse("schedule_list"),
            {"year": 2026, "month": "December, 2026"},
        )
        self.assertContains(response, "9:00 AM - 5:00 PM")
        self.assertContains(response, "6:00 PM - 7:30 PM")
        self.assertContains(response, "North Pool")
        self.assertEqual(response.context["selected_month"], "December, 2026")
        self.assertEqual(
            response.context["selected_end_date"],
            date(2027, 1, 2),
        )
        self.assertContains(response, 'data-range-start="2026-12-01"')
        self.assertContains(response, 'data-range-end="2027-01-02"')

    def test_multiple_practices_can_be_saved_on_one_day(self):
        for start_time, end_time in (("06:00", "07:00"), ("18:00", "19:00")):
            response = self.client.post(
                reverse("schedule_list"),
                {
                    "action": "save_swim_practice",
                    "date": "2026-12-03",
                    "title": "Swim practice",
                    "start_time": start_time,
                    "end_time": end_time,
                },
            )
            self.assertEqual(response.status_code, 302)

        self.assertEqual(
            SwimPractice.objects.filter(user=self.user, date="2026-12-03").count(),
            2,
        )

    def test_dryland_practice_and_meet_are_saved_and_exported(self):
        practice_response = self.client.post(
            reverse("schedule_list"),
            {
                "action": "save_swim_practice",
                "date": "2026-12-03",
                "title": "Dryland conditioning",
                "practice_type": SwimPractice.PracticeType.DRYLAND,
                "start_time": "16:00",
                "end_time": "17:00",
            },
        )
        meet_response = self.client.post(
            reverse("schedule_list"),
            {
                "action": "save_swim_meet",
                "date": "2026-12-05",
                "title": "Winter Invitational",
                "start_time": "08:00",
                "end_time": "12:00",
                "location": "North Pool",
                "notes": "Warm-up at 7:30",
            },
        )

        self.assertEqual(practice_response.status_code, 302)
        self.assertEqual(meet_response.status_code, 302)
        practice = SwimPractice.objects.get(user=self.user)
        meet = SwimMeet.objects.get(user=self.user)
        self.assertEqual(practice.practice_type, SwimPractice.PracticeType.DRYLAND)
        self.assertEqual(meet.title, "Winter Invitational")

        response = self.client.get(
            reverse("schedule_list"),
            {"year": 2026, "month": "December, 2026"},
        )
        self.assertContains(response, "Dryland practice")
        self.assertContains(response, "Winter Invitational")
        self.assertContains(response, 'data-entry-type="meet"')

        with (
            patch("scheduler.views.HTML") as pdf_renderer,
            patch(
                "scheduler.views.render_to_string",
                return_value="<table></table>",
            ) as render_template,
        ):
            pdf_renderer.return_value.write_pdf.return_value = b"%PDF test"
            export_response = self.client.get(
                reverse("schedule_export_pdf"),
                {"year": 2026, "month": "December, 2026", "view": "calendar"},
            )

        self.assertEqual(export_response.status_code, 200)
        exported_entries = [
            entry
            for week in render_template.call_args.args[1]["calendar_weeks"]
            for day in week
            for entry in day["shifts"]
        ]
        self.assertIn("meet", {entry.schedule_type for entry in exported_entries})
        self.assertIn(
            "Dryland",
            {
                entry.event_label
                for entry in exported_entries
                if entry.schedule_type == "swim"
            },
        )

    def test_swim_meet_edit_and_delete_are_scoped_to_the_logged_in_user(self):
        meet = SwimMeet.objects.create(
            user=self.user,
            date="2026-12-03",
            title="Local Meet",
            start_time="08:00",
            end_time="12:00",
        )
        other_user = User.objects.create_user(username="other-swimmer")
        other_meet = SwimMeet.objects.create(
            user=other_user,
            date="2026-12-03",
            start_time="08:00",
            end_time="12:00",
        )

        response = self.client.post(
            reverse("swim_meet_edit", args=[meet.pk]),
            {
                "date": "2026-12-04",
                "title": "Updated Local Meet",
                "start_time": "09:00",
                "end_time": "13:00",
                "location": "North Pool",
                "notes": "",
            },
        )

        self.assertEqual(response.status_code, 302)
        meet.refresh_from_db()
        self.assertEqual(meet.title, "Updated Local Meet")
        self.assertEqual(meet.date, date(2026, 12, 4))

        response = self.client.post(
            reverse("swim_meet_delete", args=[meet.pk]),
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(SwimMeet.objects.filter(pk=meet.pk).exists())
        self.assertTrue(SwimMeet.objects.filter(pk=other_meet.pk).exists())

    def test_swim_practice_rejects_end_time_before_start_time(self):
        response = self.client.post(
            reverse("schedule_list"),
            {
                "action": "save_swim_practice",
                "date": "2026-12-03",
                "title": "Swim practice",
                "start_time": "19:00",
                "end_time": "18:00",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "End time must be later than start time.")
        self.assertRegex(
            response.content.decode(),
            r'id="practice-form-collapse"\s+class="collapse show"',
        )
        self.assertFalse(SwimPractice.objects.exists())

    def test_swim_practice_delete_is_scoped_to_the_logged_in_user(self):
        practice = SwimPractice.objects.create(
            user=self.user,
            date="2026-12-03",
            start_time="18:00",
            end_time="19:00",
        )
        other_user = User.objects.create_user(username="other-coach")
        other_practice = SwimPractice.objects.create(
            user=other_user,
            date="2026-12-03",
            start_time="18:00",
            end_time="19:00",
        )

        response = self.client.post(
            reverse("swim_practice_delete", args=[practice.pk]),
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(SwimPractice.objects.filter(pk=practice.pk).exists())
        self.assertTrue(SwimPractice.objects.filter(pk=other_practice.pk).exists())

    def test_swim_practice_can_be_edited_by_its_owner(self):
        practice = SwimPractice.objects.create(
            user=self.user,
            date="2026-12-03",
            title="Morning practice",
            start_time="06:00",
            end_time="07:00",
        )

        response = self.client.post(
            reverse("swim_practice_edit", args=[practice.pk]),
            {
                "date": "2026-12-04",
                "title": "Evening practice",
                "start_time": "18:00",
                "end_time": "19:30",
                "location": "North Pool",
                "notes": "",
            },
        )

        self.assertEqual(response.status_code, 302)
        practice.refresh_from_db()
        self.assertEqual(practice.date, date(2026, 12, 4))
        self.assertEqual(practice.title, "Evening practice")
        self.assertEqual(practice.location, "North Pool")

    @patch("scheduler.views.HTML")
    @patch("scheduler.views.render_to_string", return_value="<table></table>")
    def test_december_calendar_export_includes_practices_and_full_month(
        self, render_template, pdf_renderer
    ):
        practice_date = date(2026, 12, 3)
        SwimPractice.objects.create(
            user=self.user,
            date=practice_date,
            title="Senior practice",
            start_time="18:00",
            end_time="19:30",
            location="North Pool",
        )
        ShiftEntry.objects.create(
            user=self.user,
            date=practice_date,
            overall_time="9:00 AM - 5:00 PM",
            gross_hours=8,
        )
        pdf_renderer.return_value.write_pdf.return_value = b"%PDF test"

        response = self.client.get(
            reverse("schedule_export_pdf"),
            {"year": 2026, "month": "December, 2026", "view": "calendar"},
        )

        self.assertEqual(response.status_code, 200)
        context = render_template.call_args.args[1]
        weeks = context["calendar_weeks"]
        self.assertEqual(weeks[0][0]["date"], date(2026, 11, 29))
        self.assertEqual(weeks[-1][-1]["date"], date(2027, 1, 2))
        december_day = next(
            day for week in weeks for day in week if day["date"] == practice_date
        )
        self.assertEqual(
            {entry.schedule_type for entry in december_day["shifts"]},
            {"lowes", "swim"},
        )
        self.assertEqual(
            render_template.call_args.args[0],
            "scheduler/schedule_export_calendar_pdf.html",
        )

    def test_schedule_pdf_contains_only_the_users_schedule_table(self):
        ShiftEntry.objects.create(
            user=self.user,
            date=datetime(2026, 11, 2).date(),
            overall_time="10:00 AM - 2:00 PM",
            gross_hours=4,
        )
        other_user = User.objects.create_user(username="other", password="test-pass")
        ShiftEntry.objects.create(
            user=other_user,
            date=datetime(2026, 11, 3).date(),
        )

        response = self.client.get(reverse("schedule_export_pdf"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response["Content-Disposition"].endswith('.pdf"'))
        self.assertTrue(response.content.startswith(b"%PDF"))

    @patch("scheduler.views.HTML")
    @patch("scheduler.views.render_to_string", return_value="<table></table>")
    def test_schedule_pdf_applies_date_status_month_and_sort_filters(
        self, render_template, pdf_renderer
    ):
        entries = [
            ("November, 2026", "01 Sunday", True),
            ("November, 2026", "02 Monday", False),
            ("November, 2026", "03 Tuesday", False),
            ("October, 2026", "31 Saturday", False),
        ]
        for month, date_str, is_off in entries:
            schedule_date = datetime.strptime(
                f"{date_str.split()[0]} {month}", "%d %B, %Y"
            ).date()
            ShiftEntry.objects.create(
                user=self.user,
                date=schedule_date,
                is_off=is_off,
            )
        pdf_renderer.return_value.write_pdf.return_value = b"%PDF test"

        filters = {
            "start_date": "2026-11-01",
            "month": "November, 2026",
            "status": "SCHEDULED",
        }
        for direction, expected_order in (
            ("ascending", ["02 Monday", "03 Tuesday"]),
            ("descending", ["03 Tuesday", "02 Monday"]),
        ):
            with self.subTest(direction=direction):
                response = self.client.get(
                    reverse("schedule_export_pdf"),
                    {**filters, "sort": direction},
                )

                self.assertEqual(response.status_code, 200)
                exported_shifts = render_template.call_args.args[1]["shifts"]
                self.assertEqual(
                    [shift.date.strftime("%d") for shift in exported_shifts],
                    [date.split()[0] for date in expected_order],
                )

        response = self.client.get(
            reverse("schedule_export_pdf"),
            {"month": "November, 2026"},
        )
        self.assertEqual(response.status_code, 200)
        exported_shifts = render_template.call_args.args[1]["shifts"]
        self.assertEqual(
            {shift.date.strftime("%B, %Y") for shift in exported_shifts},
            {"November, 2026"},
        )

    @patch("scheduler.views.HTML")
    @patch("scheduler.views.render_to_string", return_value="<table></table>")
    def test_schedule_pdf_respects_end_date_filter(self, render_template, pdf_renderer):
        for day in (1, 2, 3):
            ShiftEntry.objects.create(
                user=self.user,
                date=datetime(2026, 11, day).date(),
                gross_hours=4,
            )
        pdf_renderer.return_value.write_pdf.return_value = b"%PDF test"

        response = self.client.get(
            reverse("schedule_export_pdf"),
            {"end_date": "2026-11-02"},
        )

        self.assertEqual(response.status_code, 200)
        exported_shifts = render_template.call_args.args[1]["shifts"]
        self.assertEqual(
            [shift.date.day for shift in exported_shifts],
            [2, 1],
        )

    @patch("scheduler.views.HTML")
    @patch("scheduler.views.render_to_string", return_value="<table></table>")
    def test_calendar_pdf_uses_continuous_saturday_first_calendar(
        self, render_template, pdf_renderer
    ):
        WorkweekPreference.objects.create(
            user=self.user,
            week_start=WorkweekPreference.SATURDAY,
        )
        for month, date_str in (
            ("November, 2026", "01 Sunday"),
            ("November, 2026", "02 Monday"),
            ("November, 2026", "07 Saturday"),
        ):
            schedule_date = datetime.strptime(
                f"{date_str.split()[0]} {month}", "%d %B, %Y"
            ).date()
            ShiftEntry.objects.create(
                user=self.user,
                date=schedule_date,
                overall_time="10:00 AM - 2:00 PM",
                gross_hours=4,
            )
        pdf_renderer.return_value.write_pdf.return_value = b"%PDF test"

        response = self.client.get(
            reverse("schedule_export_pdf"),
            {"view": "calendar", "start_date": "2026-11-02"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            render_template.call_args.args[0],
            "scheduler/schedule_export_calendar_pdf.html",
        )
        context = render_template.call_args.args[1]
        weeks = context["calendar_weeks"]
        self.assertEqual(
            context["calendar_weekdays"],
            [
                "Saturday",
                "Sunday",
                "Monday",
                "Tuesday",
                "Wednesday",
                "Thursday",
                "Friday",
            ],
        )
        self.assertEqual(len(weeks), 2)
        self.assertEqual(
            [day["date"].isoformat() for day in weeks[0]],
            [
                "2026-10-31",
                "2026-11-01",
                "2026-11-02",
                "2026-11-03",
                "2026-11-04",
                "2026-11-05",
                "2026-11-06",
            ],
        )
        self.assertFalse(weeks[0][0]["in_range"])
        self.assertEqual(
            [shift.date.isoformat() for shift in weeks[0][2]["shifts"]],
            ["2026-11-02"],
        )
        self.assertTrue(weeks[0][2]["month_label"])
        self.assertEqual(weeks[1][0]["date"].isoformat(), "2026-11-07")

    @patch("scheduler.views.HTML")
    @patch("scheduler.views.render_to_string", return_value="<table></table>")
    def test_week_pdf_can_start_saturday_without_changing_workweek_preference(
        self, render_template, pdf_renderer
    ):
        preference = WorkweekPreference.objects.create(
            user=self.user,
            week_start=WorkweekPreference.SUNDAY,
        )
        pdf_renderer.return_value.write_pdf.return_value = b"%PDF test"

        response = self.client.get(
            reverse("schedule_export_pdf"),
            {
                "view": "calendar",
                "start_date": "2026-11-28",
                "end_date": "2026-12-04",
                "calendar_week_start": "saturday",
            },
        )

        self.assertEqual(response.status_code, 200)
        context = render_template.call_args.args[1]
        self.assertEqual(
            context["calendar_weekdays"],
            [
                "Saturday",
                "Sunday",
                "Monday",
                "Tuesday",
                "Wednesday",
                "Thursday",
                "Friday",
            ],
        )
        self.assertEqual(len(context["calendar_weeks"]), 1)
        preference.refresh_from_db()
        self.assertEqual(preference.week_start, WorkweekPreference.SUNDAY)

    @patch("scheduler.views.HTML")
    def test_calendar_pdf_template_leaves_off_shift_details_blank(self, pdf_renderer):
        ShiftEntry.objects.create(
            user=self.user,
            date=datetime(2026, 11, 6).date(),
            is_off=True,
            gross_hours=0,
        )
        pdf_renderer.return_value.write_pdf.return_value = b"%PDF test"

        response = self.client.get(
            reverse("schedule_export_pdf"),
            {"view": "calendar"},
        )

        self.assertEqual(response.status_code, 200)
        html = pdf_renderer.call_args.kwargs["string"]
        self.assertIn("6", html)
        self.assertNotIn("Off / None", html)
        self.assertNotIn("0.00 hrs", html)

    def test_calendar_pdf_fits_calendar_table_on_one_page(self):
        ranges = (
            (date(2026, 11, 1), date(2026, 11, 30)),
            (date(2026, 1, 1), date(2026, 12, 31)),
        )
        for range_start, range_end in ranges:
            with self.subTest(range_start=range_start, range_end=range_end):
                calendar_entries = [
                    SimpleNamespace(
                        date=range_start + timedelta(days=2),
                        schedule_type="swim",
                        title="Practice " * 20,
                        overall_time="6:00 PM - 7:00 PM",
                        location="North Pool",
                        notes="Practice details " * 40,
                    )
                ]
                calendar_weeks = build_calendar_weeks(
                    calendar_entries,
                    range_start,
                    range_end,
                    WorkweekPreference.SUNDAY,
                )
                row_height = (
                    CALENDAR_PAGE_HEIGHT_INCHES - CALENDAR_HEADER_HEIGHT_INCHES
                ) / len(calendar_weeks)
                html = render_to_string(
                    "scheduler/schedule_export_calendar_pdf.html",
                    {
                        "calendar_weeks": calendar_weeks,
                        "calendar_weekdays": [
                            "Sunday",
                            "Monday",
                            "Tuesday",
                            "Wednesday",
                            "Thursday",
                            "Friday",
                            "Saturday",
                        ],
                        "calendar_row_height": row_height,
                        "calendar_content_height": row_height - 0.06,
                        "calendar_font_size": min(8, max(3, row_height * 72 * 0.45)),
                    },
                )

                pages = WeasyPrintHTML(string=html).render().pages

                self.assertEqual(len(pages), 1)
                self.assertEqual(html.count("<table>"), 1)
                self.assertNotIn("<h1", html)
                self.assertNotIn("<nav", html)
