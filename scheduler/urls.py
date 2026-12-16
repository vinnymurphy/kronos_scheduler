from django.urls import path

from .views import (
    kronos_parser_view,
    save_shifts_api,
    schedule_export_pdf_view,
    schedule_list_view,
    schedule_upload_view,
    swim_meet_delete_view,
    swim_meet_edit_view,
    swim_practice_delete_view,
    swim_practice_edit_view,
)

urlpatterns = [
    path("", schedule_list_view, name="schedule_list"),
    path("export/pdf/", schedule_export_pdf_view, name="schedule_export_pdf"),
    path("upload/", schedule_upload_view, name="schedule_upload"),
    path("parser/", kronos_parser_view, name="kronos_parser"),
    path("api/save-shifts/", save_shifts_api, name="save_shifts_api"),
    path(
        "practices/<int:practice_id>/delete/",
        swim_practice_delete_view,
        name="swim_practice_delete",
    ),
    path(
        "practices/<int:practice_id>/edit/",
        swim_practice_edit_view,
        name="swim_practice_edit",
    ),
    path(
        "meets/<int:meet_id>/delete/",
        swim_meet_delete_view,
        name="swim_meet_delete",
    ),
    path(
        "meets/<int:meet_id>/edit/",
        swim_meet_edit_view,
        name="swim_meet_edit",
    ),
]
