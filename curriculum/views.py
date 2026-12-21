from django.shortcuts import render
from django.views import View

from accounts.models import User
from accounts.permissions import RoleRequiredMixin
from curriculum.forms import SyllabusImportForm
from curriculum.models import SyllabusImportBatch
from curriculum.services.ingestion import ingest_syllabus


class SyllabusImportView(RoleRequiredMixin, View):
    allowed_roles = (User.Role.ADMIN, User.Role.ACADEMIC_OPS)
    template_name = "curriculum/syllabus_import.html"

    def get(self, request):
        form = SyllabusImportForm()
        recent_batches = SyllabusImportBatch.objects.select_related("subject", "uploaded_by")[:10]
        return render(
            request,
            self.template_name,
            {"form": form, "recent_batches": recent_batches},
        )

    def post(self, request):
        form = SyllabusImportForm(request.POST, request.FILES)
        result = None
        if form.is_valid():
            uploaded = form.cleaned_data["syllabus_file"]
            try:
                raw_text = uploaded.read().decode("utf-8")
            except UnicodeDecodeError:
                form.add_error("syllabus_file", "File must be UTF-8 encoded text.")
            else:
                result = ingest_syllabus(
                    subject=form.cleaned_data["subject"],
                    raw_content=raw_text,
                    source_format=form.cleaned_data["source_format"],
                    source_filename=uploaded.name,
                    uploaded_by=request.user,
                    commit=not form.cleaned_data["dry_run"],
                    replace_existing=form.cleaned_data["replace_existing"],
                )
        recent_batches = SyllabusImportBatch.objects.select_related("subject", "uploaded_by")[:10]
        return render(
            request,
            self.template_name,
            {"form": form, "result": result, "recent_batches": recent_batches},
        )
