import json
from calendar import day_name
from datetime import datetime, timedelta
from decimal import InvalidOperation
from io import TextIOWrapper

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import DatabaseError, transaction
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import (
    require_http_methods,
    require_POST,
    require_safe,
)
from weasyprint import HTML

from .forms import ScheduleUploadForm
from .models import ShiftEntry, WorkweekPreference
from .parsers import parse_kronos_schedule, parse_past_hours
from .services import import_schedule_json, save_api_shift, save_pasted_shift

WEEK_START_WEEKDAY = {
    WorkweekPreference.SUNDAY: 6,
    WorkweekPreference.MONDAY: 0,
    WorkweekPreference.SATURDAY: 5,
}


@login_required
@require_http_methods(["GET", "POST"])
def schedule_upload_view(request):
    if request.method == "POST":
        form = ScheduleUploadForm(request.POST, request.FILES)
        if form.is_valid():
            json_data = None
            raw_text = None

            # Check if a JSON file was uploaded
            json_file = form.cleaned_data.get("json_file")
            if json_file:
                try:
                    with TextIOWrapper(json_file.file, encoding="utf-8") as json_stream:
                        json_data = json.load(json_stream)
                except json.JSONDecodeError as e:
                    form.add_error("json_file", f"Invalid JSON file: {e}")
                except UnicodeDecodeError:
                    form.add_error(
                        "json_file", "Uploaded JSON file must use UTF-8 encoding."
                    )

            # Otherwise, check if raw text was pasted
            elif form.cleaned_data.get("raw_text"):
                raw_input = form.cleaned_data["raw_text"]
                raw_text = raw_input
                try:
                    json_data = json.loads(raw_input)
                except json.JSONDecodeError:
                    try:
                        json_data = parse_kronos_schedule(raw_input)
                    except ValueError as error:
                        form.add_error("raw_text", str(error))

            if json_data is not None and not form.errors:
                if not isinstance(json_data, dict):
                    field = "json_file" if json_file else "raw_text"
                    form.add_error(field, "Schedule data must be a JSON object.")
                elif json_data:
                    try:
                        import_record = import_schedule_json(
                            request.user,
                            json_data,
                            raw_text=raw_text,
                        )
                    except (
                        DatabaseError,
                        InvalidOperation,
                        KeyError,
                        TypeError,
                        ValidationError,
                        ValueError,
                    ) as error:
                        form.add_error(None, f"Unable to import schedule: {error}")
                    else:
                        import_year = (
                            import_record.shifts.order_by("date")
                            .values_list("date__year", flat=True)
                            .first()
                        )
                        return redirect_to_schedule_year(
                            import_year or timezone.localdate().year
                        )
    else:
        form = ScheduleUploadForm()

    return render(request, "scheduler/upload.html", {"form": form})


@ensure_csrf_cookie
@require_safe
def kronos_parser_view(request):
    return render(request, "scheduler/kronos_parser.html")


def parse_shift_date(shift):
    date_value = shift.get("date")
    if date_value:
        shift_date = parse_date(date_value)
        if shift_date is None:
            raise ValueError("Shift date must use YYYY-MM-DD format.")
        return shift_date

    try:
        return datetime.strptime(
            f"{shift['dayNum']} {shift['month']}", "%d %B, %Y"
        ).date()
    except KeyError as error:
        raise ValueError(
            "Each shift must include a date or month and dayNum."
        ) from error


@login_required
@require_POST
def save_shifts_api(request):
    try:
        data = json.loads(request.body)
        shifts_data = data.get("shifts", [])

        # Optional: Clear existing entries for a fresh sync or update iteratively
        # ShiftEntry.objects.filter(user=request.user).delete()

        with transaction.atomic():
            saved_dates = set()
            for s in shifts_data:
                shift_date = parse_shift_date(s)

                save_api_shift(request.user, shift_date, s)
                saved_dates.add(shift_date)
            saved_count = len(saved_dates)

        return JsonResponse(
            {
                "status": "success",
                "message": f"Successfully saved {saved_count} shift records!",
            }
        )
    except (
        json.JSONDecodeError,
        TypeError,
        ValueError,
        ValidationError,
        DatabaseError,
    ) as e:
        return JsonResponse({"status": "error", "message": str(e)}, status=400)


@login_required
@require_http_methods(["GET", "POST"])
def schedule_list_view(request):
    current_year = timezone.localdate().year
    try:
        selected_year = int(request.GET.get("year") or current_year)
    except ValueError:
        return HttpResponseBadRequest("Invalid year.")
    if not 1 <= selected_year <= 9999:
        return HttpResponseBadRequest("Invalid year.")

    if request.method == "POST":
        if request.POST.get("action") == "save_workweek_start":
            week_start = request.POST.get("week_start")
            valid_starts = dict(WorkweekPreference.WEEK_START_CHOICES)
            if week_start not in valid_starts:
                messages.error(
                    request,
                    "Choose Sunday, Monday, or Saturday as the workweek start.",
                )
            else:
                WorkweekPreference.objects.update_or_create(
                    user=request.user,
                    defaults={"week_start": week_start},
                )
                messages.success(request, "Workweek start preference saved.")
                return redirect_to_schedule_year(selected_year)
        elif request.POST.get("action") == "parse_past_hours":
            raw_hours = request.POST.get("past_hours", "")
            try:
                try:
                    year = int(request.POST.get("year", timezone.localdate().year))
                except ValueError as error:
                    raise ValueError("Enter a valid four-digit year.") from error
                if year < 1 or year > 9999:
                    raise ValueError("Enter a valid four-digit year.")
                parsed_shifts = parse_past_hours(raw_hours, default_year=year)
                with transaction.atomic():
                    for shift in parsed_shifts:
                        save_pasted_shift(request.user, shift)
                messages.success(
                    request,
                    f"Saved {len(parsed_shifts)} workday"
                    f"{'' if len(parsed_shifts) == 1 else 's'} from the pasted hours.",
                )
                return redirect_to_schedule_year(parsed_shifts[0]["date"].year)
            except ValueError as error:
                messages.error(request, str(error))
        else:
            messages.error(request, "Choose a valid schedule action.")

    user_shifts = ShiftEntry.objects.filter(user=request.user)
    available_years = {
        current_year,
        selected_year,
        *(year.year for year in user_shifts.dates("date", "year", order="DESC")),
    }
    unique_months = [
        month.strftime("%B, %Y")
        for month in user_shifts.filter(date__year=selected_year).dates(
            "date", "month", order="DESC"
        )
    ]
    shifts = get_schedule_shifts(request.user).filter(date__year=selected_year)

    return render(
        request,
        "scheduler/schedule_list.html",
        {
            "shifts": shifts,
            "unique_months": unique_months,
            "available_years": sorted(available_years, reverse=True),
            "selected_year": selected_year,
            "week_start": get_workweek_start(request.user),
            "current_year": current_year,
            "past_hours_input": request.POST.get("past_hours", ""),
            "past_hours_year": request.POST.get("year", selected_year),
        },
    )


@login_required
@require_safe
def schedule_export_pdf_view(request):
    try:
        filters = get_schedule_export_filters(request)
    except ValueError as error:
        return HttpResponseBadRequest(str(error))

    all_shifts_query = get_schedule_shifts(request.user)
    if filters["year"] is not None:
        all_shifts_query = all_shifts_query.filter(date__year=filters["year"])
    all_shifts = list(all_shifts_query)
    shifts = filter_schedule_shifts(
        all_shifts,
        month=filters["month"],
        status=filters["status"],
        start_date=filters["start_date"],
        end_date=filters["end_date"],
        sort_direction=filters["sort_direction"],
    )

    if filters["view"] == "calendar":
        range_start = filters["start_date"] or min(
            (shift.date for shift in all_shifts), default=None
        )
        range_end = filters["end_date"] or max(
            (shift.date for shift in all_shifts), default=None
        )
        week_start = get_workweek_start(request.user)
        calendar_weeks = build_calendar_weeks(
            shifts, range_start, range_end, week_start
        )
        template_name = "scheduler/schedule_export_calendar_pdf.html"
        first_weekday = WEEK_START_WEEKDAY[week_start]
        context = {
            "calendar_weeks": calendar_weeks,
            "calendar_weekdays": [
                day_name[(first_weekday + offset) % 7] for offset in range(7)
            ],
        }
    else:
        template_name = "scheduler/schedule_export_pdf.html"
        context = {"shifts": shifts}

    html = render_to_string(
        template_name,
        context,
    )
    pdf = HTML(
        string=html,
        base_url=request.build_absolute_uri("/"),
    ).write_pdf()
    response = HttpResponse(pdf, content_type="application/pdf")
    pdf_file = f"schedule-{datetime.now().isoformat()}.pdf"
    response["Content-Disposition"] = f'attachment; filename="{pdf_file}"'
    return response


def get_schedule_export_filters(request):
    year_value = request.GET.get("year", "")
    selected_year = None
    if year_value:
        try:
            selected_year = int(year_value)
        except ValueError:
            raise ValueError("Invalid year.") from None
        if not 1 <= selected_year <= 9999:
            raise ValueError("Invalid year.")

    start_date_value = request.GET.get("start_date", "")
    start_date = parse_date(start_date_value) if start_date_value else None
    if start_date_value and start_date is None:
        raise ValueError("Invalid start date. Use YYYY-MM-DD.")
    end_date_value = request.GET.get("end_date", "")
    end_date = parse_date(end_date_value) if end_date_value else None
    if end_date_value and end_date is None:
        raise ValueError("Invalid end date. Use YYYY-MM-DD.")
    if start_date and end_date and end_date < start_date:
        raise ValueError("End date must be on or after start date.")

    month = request.GET.get("month", "ALL")
    status = request.GET.get("status", "ALL")
    sort_direction = request.GET.get("sort", "descending")
    view = request.GET.get("view", "table")
    if status not in {"ALL", "SCHEDULED", "OFF"}:
        raise ValueError("Invalid schedule status.")
    if sort_direction not in {"ascending", "descending"}:
        raise ValueError("Invalid sort direction.")
    if view not in {"table", "calendar"}:
        raise ValueError("Invalid schedule view.")
    return {
        "year": selected_year,
        "start_date": start_date,
        "end_date": end_date,
        "month": month,
        "status": status,
        "sort_direction": sort_direction,
        "view": view,
    }


def filter_schedule_shifts(
    shifts, month, status, start_date, end_date, sort_direction="descending"
):
    filtered_shifts = []
    for shift in shifts:
        if start_date and shift.date < start_date:
            continue
        if end_date and shift.date > end_date:
            continue
        if month != "ALL" and shift.date.strftime("%B, %Y") != month:
            continue
        if status == "SCHEDULED" and shift.is_off:
            continue
        if status == "OFF" and not shift.is_off:
            continue
        filtered_shifts.append(shift)

    return sorted(
        filtered_shifts,
        key=lambda shift: shift.date,
        reverse=sort_direction == "descending",
    )


def build_calendar_weeks(shifts, range_start, range_end, week_start):
    if range_start is None or range_end is None or range_start > range_end:
        return []

    shifts_by_date = {}
    for shift in shifts:
        shifts_by_date.setdefault(shift.date, []).append(shift)

    first_weekday = WEEK_START_WEEKDAY[week_start]
    calendar_start = range_start - timedelta(
        days=(range_start.weekday() - first_weekday) % 7
    )
    calendar_end = range_end + timedelta(
        days=(first_weekday - 1 - range_end.weekday()) % 7
    )
    weeks = []
    current_day = calendar_start
    while current_day <= calendar_end:
        week = []
        for _ in range(7):
            week.append(
                {
                    "date": current_day,
                    "in_range": range_start <= current_day <= range_end,
                    "month_label": (current_day == range_start or current_day.day == 1),
                    "shifts": shifts_by_date.get(current_day, []),
                }
            )
            current_day += timedelta(days=1)
        weeks.append(week)
    return weeks


def get_workweek_start(user):
    return (
        WorkweekPreference.objects.filter(user=user)
        .values_list("week_start", flat=True)
        .first()
        or WorkweekPreference.SUNDAY
    )


def redirect_to_schedule_year(year):
    if year == timezone.localdate().year:
        return redirect("schedule_list")
    return redirect(f"{reverse('schedule_list')}?year={year}")


def get_schedule_shifts(user):
    return ShiftEntry.objects.filter(user=user).order_by("-date")
