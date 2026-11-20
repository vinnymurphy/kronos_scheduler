from pathlib import Path

from django.core.exceptions import ValidationError
from django.forms import CharField, FileField, Form, Textarea
from django.forms.widgets import FileInput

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
