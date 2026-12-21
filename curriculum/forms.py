from django import forms

from curriculum.models import Subject, SyllabusImportBatch


class SyllabusImportForm(forms.Form):
    subject = forms.ModelChoiceField(queryset=Subject.objects.filter(is_active=True))
    source_format = forms.ChoiceField(choices=SyllabusImportBatch.SourceFormat.choices)
    syllabus_file = forms.FileField()
    replace_existing = forms.BooleanField(required=False, initial=False)
    dry_run = forms.BooleanField(required=False, initial=False, label="Validate only (dry run)")
