from pathlib import Path
from typing import ClassVar

from django.core.exceptions import ValidationError
from django.forms import (
    CharField,
    ChoiceField,
    FileField,
    Form,
    ModelForm,
    Textarea,
    TimeInput,
)
from django.forms.widgets import DateInput, FileInput

from .models import SwimMeet, SwimPractice

MAX_JSON_UPLOAD_SIZE = 5 * 1024 * 1024


class ScheduleUploadForm(Form):
    json_file = FileField(
        required=False,
        widget=FileInput(attrs={"accept": ".json,application/json"}),
        help_text="Upload a .json file no larger than 5 MiB.",
    )
    raw_text = CharField(
        required=False,
        strip=False,
        widget=Textarea(
            attrs={
                "rows": 10,
                "placeholder": ("Paste your raw Kronos text schedule here..."),
            }
        ),
        help_text="Paste structured Kronos JSON or raw Kronos schedule text.",
    )

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get("json_file") and cleaned_data.get("raw_text"):
            raise ValidationError("Submit a JSON file or pasted schedule, not both.")
        return cleaned_data

    def clean_json_file(self):
        uploaded_file = self.cleaned_data.get("json_file")
        if not uploaded_file:
            return uploaded_file
        if uploaded_file.size > MAX_JSON_UPLOAD_SIZE:
            raise ValidationError("JSON files must be no larger than 5 MiB.")
        if Path(uploaded_file.name).suffix.lower() != ".json":
            raise ValidationError("Upload a file with the .json extension.")
        return uploaded_file


class SwimPracticeForm(ModelForm):
    practice_type = ChoiceField(
        choices=SwimPractice.PracticeType.choices,
        required=False,
        initial=SwimPractice.PracticeType.SWIM,
    )

    class Meta:
        model = SwimPractice
        fields = (
            "date",
            "title",
            "practice_type",
            "start_time",
            "end_time",
            "location",
            "notes",
        )
        widgets: ClassVar[dict[str, object]] = {
            "date": DateInput(attrs={"type": "date"}),
            "start_time": TimeInput(attrs={"type": "time"}, format="%H:%M"),
            "end_time": TimeInput(attrs={"type": "time"}, format="%H:%M"),
            "notes": Textarea(attrs={"rows": 2}),
        }

    def clean_practice_type(self):
        return self.cleaned_data.get("practice_type") or SwimPractice.PracticeType.SWIM


class SwimMeetForm(ModelForm):
    class Meta:
        model = SwimMeet
        fields = ("date", "title", "start_time", "end_time", "location", "notes")
        widgets: ClassVar[dict[str, object]] = {
            "date": DateInput(attrs={"type": "date"}),
            "start_time": TimeInput(attrs={"type": "time"}, format="%H:%M"),
            "end_time": TimeInput(attrs={"type": "time"}, format="%H:%M"),
            "notes": Textarea(attrs={"rows": 2}),
        }
